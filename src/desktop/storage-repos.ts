import {randomUUID} from 'node:crypto';
import type {StorageDbContext} from './storage-db.js';

const searchKeyProviders=['tavily','bocha','serper'];
const searchProviders=[...searchKeyProviders,'searxng'];

export function createSettingsMethods(ctx:StorageDbContext):Record<string,(args?:any)=>any>{
  const {transaction,meta,setMeta}=ctx;

  function readSearchProviderPrefs(){
    const storedProvider=String(meta('searchProvider','tavily')||'tavily');
    const searchProvider=searchProviders.includes(storedProvider)?storedProvider:'tavily';
    return {
      searchProvider,
      searchProviderEnabled:!!meta('searchProviderEnabled',false),
      searchProviderBaseUrl:String(meta('searchProviderBaseUrl','')??''),
      hasSearchProviderKey:!!meta(`searchProviderApiKeyEnc:${searchProvider}`,''),
    };
  }

  function readAiServicePrefs(){
    return {
      ...readSearchProviderPrefs(),
      modalEnabled:meta('modalEnabled',true)!==false,
      hasModalCredentials:!!(meta('modalTokenIdEnc','')&&meta('modalTokenSecretEnc','')),
    };
  }

  return {
    searchEngineGet:()=>meta('searchEngine','bing'),
    searchEngineSet:args=>transaction(()=>{
      const allowed=['bing','google','baidu','duckduckgo','custom'];
      const engine=typeof args?.engine==='string'&&allowed.includes(args.engine)?args.engine:'bing';
      const customUrl=typeof args?.customUrl==='string'?args.customUrl.trim().slice(0,500):'';
      if(engine==='custom'&&(!customUrl||!customUrl.includes('{query}')))throw new Error('自定义搜索引擎模板必须包含 {query}');
      setMeta('searchEngine',engine);
      if(customUrl||engine!=='custom')setMeta('searchEngineCustomUrl',customUrl);
      return {engine,customUrl:meta('searchEngineCustomUrl','')};
    }),
    searchProviderRuntimeConfig:()=>{
      const {searchProvider:provider,searchProviderEnabled:enabled,searchProviderBaseUrl:baseUrl}=readSearchProviderPrefs();
      return {
        enabled,provider,baseUrl,
        apiKeyEnc:String(meta(`searchProviderApiKeyEnc:${provider}`,'')??''),
      };
    },
    aiCredentialPreviewConfig:()=>({
      prefs:readAiServicePrefs(),
      searchKeys:Object.fromEntries(searchKeyProviders.map(provider=>[
        provider,String(meta(`searchProviderApiKeyEnc:${provider}`,'')??''),
      ])),
      modalTokenId:String(meta('modalTokenIdEnc','')??''),
      modalTokenSecret:String(meta('modalTokenSecretEnc','')??''),
    }),
    searchProviderSet:args=>transaction(()=>{
      const current=readSearchProviderPrefs();
      const provider=typeof args?.provider==='string'&&searchProviders.includes(args.provider)?args.provider:current.searchProvider;
      if(args?.clearKey){
        if(!searchKeyProviders.includes(provider))return current;
        setMeta(`searchProviderApiKeyEnc:${provider}`,'');
        if(provider===current.searchProvider)setMeta('searchProviderEnabled',false);
        return readSearchProviderPrefs();
      }
      const enabled=typeof args?.enabled==='boolean'?args.enabled:current.searchProviderEnabled;
      const baseUrl=typeof args?.baseUrl==='string'?args.baseUrl.trim().slice(0,500):current.searchProviderBaseUrl;
      if(provider==='searxng'&&enabled&&(!baseUrl||!/^https?:\/\//i.test(baseUrl)))throw new Error('启用 SearXNG 时必须填写有效的 HTTP(S) 服务地址');
      setMeta('searchProviderEnabled',enabled);
      setMeta('searchProvider',provider);
      if(typeof args?.baseUrl==='string')setMeta('searchProviderBaseUrl',baseUrl);
      if(typeof args?.apiKeyEnc==='string'&&args.apiKeyEnc&&provider!=='searxng')setMeta(`searchProviderApiKeyEnc:${provider}`,args.apiKeyEnc);
      const hasKey=!!meta(`searchProviderApiKeyEnc:${provider}`,'');
      if(enabled&&provider!=='searxng'&&!hasKey)throw new Error('启用该 Search Provider 时必须先填写 API Key');
      return {
        searchProviderEnabled:enabled,
        searchProvider:provider,
        searchProviderBaseUrl:baseUrl,
        hasSearchProviderKey:hasKey,
      };
    }),
    modalRuntimeConfig:()=>({
      enabled:meta('modalEnabled',true)!==false,
      tokenIdEnc:String(meta('modalTokenIdEnc','')??''),
      tokenSecretEnc:String(meta('modalTokenSecretEnc','')??''),
    }),
    modalSet:args=>transaction(()=>{
      const enabled=typeof args?.enabled==='boolean'?args.enabled:meta('modalEnabled',true)!==false;
      setMeta('modalEnabled',enabled);
      if(args?.clearCredentials){
        setMeta('modalTokenIdEnc','');
        setMeta('modalTokenSecretEnc','');
      }else{
        if(typeof args?.tokenIdEnc==='string'&&args.tokenIdEnc)setMeta('modalTokenIdEnc',args.tokenIdEnc);
        if(typeof args?.tokenSecretEnc==='string'&&args.tokenSecretEnc)setMeta('modalTokenSecretEnc',args.tokenSecretEnc);
      }
      const hasModalCredentials=!!(meta('modalTokenIdEnc','')&&meta('modalTokenSecretEnc',''));
      return {modalEnabled:enabled,hasModalCredentials};
    }),
    browserPrefs:()=>({
      searchEngine:meta('searchEngine','bing'),
      customSearchUrl:meta('searchEngineCustomUrl',''),
      ...readAiServicePrefs(),
      passwordSavePrompt:meta('passwordSavePrompt',true)!==false,
      passwordAutoFill:meta('passwordAutoFill',true)!==false,
      downloadDir:String(meta('downloadDir','')??''),
      downloadAskSave:!!meta('downloadAskSave',false),
    }),
    autofillPrefsSet:args=>transaction(()=>{
      if(typeof args?.savePrompt==='boolean')setMeta('passwordSavePrompt',args.savePrompt);
      if(typeof args?.autoFill==='boolean')setMeta('passwordAutoFill',args.autoFill);
      return {passwordSavePrompt:meta('passwordSavePrompt',true)!==false,passwordAutoFill:meta('passwordAutoFill',true)!==false};
    }),
    downloadPrefsSet:args=>transaction(()=>{
      if(typeof args?.downloadDir==='string')setMeta('downloadDir',args.downloadDir.trim().slice(0,500));
      if(typeof args?.askSave==='boolean')setMeta('downloadAskSave',args.askSave);
      return {downloadDir:String(meta('downloadDir','')??''),downloadAskSave:!!meta('downloadAskSave',false)};
    }),
  };
}

export function createBrowserMethods(ctx:StorageDbContext):Record<string,(args?:any)=>any>{
  const {get,all,run,transaction,profileIdOf,validHttpUrl,defaultFolderId,otherFolderId,defaultFoldersFor}=ctx;

  return {
    historyRecord:args=>transaction(()=>{
      const pid=profileIdOf(args),url=validHttpUrl(args.url),title=typeof args.title==='string'&&args.title.trim()?args.title.trim().slice(0,300):url,ts=Date.now();
      const isTyped=args.transition==='typed';
      run(`INSERT INTO browser_history(id,profile_id,url,title,visited_at,visit_count,typed_count,last_transition,updated_at,deleted_at) VALUES (?,?,?,?,?,1,?,?,?,NULL)
        ON CONFLICT(profile_id,url) DO UPDATE SET title=CASE WHEN excluded.title<>excluded.url THEN excluded.title ELSE browser_history.title END,visited_at=excluded.visited_at,visit_count=browser_history.visit_count+1,typed_count=browser_history.typed_count+?,last_transition=excluded.last_transition,updated_at=excluded.updated_at,deleted_at=NULL`,
        randomUUID(),pid,url,title,ts,isTyped?1:0,isTyped?'typed':'link',ts,isTyped?1:0);
      return true;
    }),
    historyList:args=>{
      const pid=profileIdOf(args),query=typeof args.query==='string'?args.query.trim():'';
      if(query.length>1000)throw new Error('无效搜索词');
      const limit=Math.min(200,Math.max(1,Number(args.limit)||100));
      const items=query
        ?all('SELECT id,url,title,visited_at AS visitedAt,visit_count AS visitCount,typed_count AS typedCount FROM browser_history WHERE profile_id=? AND deleted_at IS NULL AND (instr(lower(title),lower(?))>0 OR instr(lower(url),lower(?))>0) ORDER BY visited_at DESC LIMIT ?',pid,query,query,limit)
        :all('SELECT id,url,title,visited_at AS visitedAt,visit_count AS visitCount,typed_count AS typedCount FROM browser_history WHERE profile_id=? AND deleted_at IS NULL ORDER BY visited_at DESC LIMIT ?',pid,limit);
      return {items};
    },
    historyRemove:args=>transaction(()=>{
      if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效历史 ID');
      const pid=profileIdOf(args);
      if(pid)run('DELETE FROM browser_history WHERE id=? AND profile_id=?',args.id,pid);
      else run('DELETE FROM browser_history WHERE id=?',args.id);
      return true;
    }),
    historyClear:args=>transaction(()=>{const pid=profileIdOf(args);if(pid)run('DELETE FROM browser_history WHERE profile_id=?',pid);else run('DELETE FROM browser_history');return true;}),
    searchHistoryRecord:args=>transaction(()=>{
      const pid=profileIdOf(args),query=typeof args.query==='string'?args.query.trim().slice(0,500):'';
      if(!query)return false;
      const engineId=typeof args.engineId==='string'&&args.engineId.trim()?args.engineId.trim().slice(0,40):'bing';
      const ts=Date.now();
      const existing=get('SELECT id,count FROM search_history WHERE profile_id=? AND lower(query)=lower(?) AND deleted_at IS NULL',pid,query);
      if(existing){
        run('UPDATE search_history SET query=?,engine_id=?,searched_at=?,count=count+1,updated_at=? WHERE id=?',query,engineId,ts,ts,existing.id);
      }else{
        run('INSERT INTO search_history(id,profile_id,query,engine_id,searched_at,count,updated_at) VALUES (?,?,?,?,?,1,?)',randomUUID(),pid,query,engineId,ts,ts);
      }
      return true;
    }),
    searchHistoryList:args=>{
      const pid=profileIdOf(args),query=typeof args.query==='string'?args.query.trim():'';
      if(query.length>1000)throw new Error('无效搜索词');
      const limit=Math.min(200,Math.max(1,Number(args.limit)||100));
      const items=query
        ?all('SELECT id,query,engine_id AS engineId,searched_at AS searchedAt,count FROM search_history WHERE profile_id=? AND deleted_at IS NULL AND instr(lower(query),lower(?))>0 ORDER BY searched_at DESC LIMIT ?',pid,query,limit)
        :all('SELECT id,query,engine_id AS engineId,searched_at AS searchedAt,count FROM search_history WHERE profile_id=? AND deleted_at IS NULL ORDER BY searched_at DESC LIMIT ?',pid,limit);
      return {items};
    },
    searchHistoryRemove:args=>transaction(()=>{
      if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效搜索记录 ID');
      const pid=profileIdOf(args);
      if(pid)run('DELETE FROM search_history WHERE id=? AND profile_id=?',args.id,pid);
      else run('DELETE FROM search_history WHERE id=?',args.id);
      return true;
    }),
    searchHistoryClear:args=>transaction(()=>{const pid=profileIdOf(args);if(pid)run('DELETE FROM search_history WHERE profile_id=?',pid);else run('DELETE FROM search_history');return true;}),
    clearBrowserData:args=>transaction(()=>{
      const pid=profileIdOf(args);
      const since=Number.isFinite(args?.since)?Number(args.since):0;
      if(args?.history)run('DELETE FROM browser_history WHERE profile_id=? AND visited_at>=?',pid,since);
      if(args?.searchHistory)run('DELETE FROM search_history WHERE profile_id=? AND searched_at>=?',pid,since);
      if(args?.passwords)run('DELETE FROM saved_logins WHERE profile_id=? AND created_at>=?',pid,since);
      return true;
    }),
    loginList:args=>{
      const pid=profileIdOf(args),q=typeof args?.query==='string'?args.query.trim():'';
      if(q.length>500)throw new Error('无效搜索词');
      const items=q
        ?all('SELECT id,origin,signon_realm AS signonRealm,username,times_used AS timesUsed,last_used_at AS lastUsedAt,created_at AS createdAt,updated_at AS updatedAt FROM saved_logins WHERE profile_id=? AND never_save=0 AND deleted_at IS NULL AND (instr(lower(origin),lower(?))>0 OR instr(lower(username),lower(?))>0) ORDER BY updated_at DESC',pid,q,q)
        :all('SELECT id,origin,signon_realm AS signonRealm,username,times_used AS timesUsed,last_used_at AS lastUsedAt,created_at AS createdAt,updated_at AS updatedAt FROM saved_logins WHERE profile_id=? AND never_save=0 AND deleted_at IS NULL ORDER BY updated_at DESC',pid);
      const neverList=all('SELECT id,origin,created_at AS createdAt FROM saved_logins WHERE profile_id=? AND never_save=1 AND deleted_at IS NULL ORDER BY updated_at DESC',pid);
      return {items,neverList};
    },
    loginCandidates:args=>{
      const pid=profileIdOf(args),origin=typeof args?.origin==='string'?args.origin.trim():'';
      if(!origin)return {items:[],neverSave:false};
      const never=!!get('SELECT id FROM saved_logins WHERE profile_id=? AND origin=? AND never_save=1 AND deleted_at IS NULL',pid,origin);
      if(never)return {items:[],neverSave:true};
      const items=all('SELECT id,origin,username FROM saved_logins WHERE profile_id=? AND origin=? AND never_save=0 AND deleted_at IS NULL ORDER BY times_used DESC,updated_at DESC LIMIT 20',pid,origin);
      return {items,neverSave:false};
    },
    loginGet:args=>{
      const pid=profileIdOf(args),id=typeof args?.id==='string'?args.id.trim():'';
      if(!id)throw new Error('无效凭据 ID');
      return get('SELECT id,profile_id AS profileId,origin,signon_realm AS signonRealm,username,password_enc AS passwordEnc,never_save AS neverSave FROM saved_logins WHERE id=? AND profile_id=? AND deleted_at IS NULL',id,pid)??null;
    },
    loginSave:args=>transaction(()=>{
      const pid=profileIdOf(args);
      const origin=typeof args?.origin==='string'?args.origin.trim().slice(0,500):'';
      const username=typeof args?.username==='string'?args.username.trim().slice(0,300):'';
      const passwordEnc=typeof args?.passwordEnc==='string'?args.passwordEnc:'';
      if(!origin||!passwordEnc)throw new Error('站点与密码不能为空');
      const signonRealm=typeof args?.signonRealm==='string'&&args.signonRealm.trim()?args.signonRealm.trim().slice(0,500):origin;
      const ts=Date.now();
      if(typeof args?.id==='string'&&args.id.trim()){
        const existingById=get('SELECT id FROM saved_logins WHERE id=? AND profile_id=? AND deleted_at IS NULL',args.id.trim(),pid);
        if(existingById){
          run('UPDATE saved_logins SET origin=?,signon_realm=?,username=?,password_enc=?,never_save=0,updated_at=? WHERE id=?',origin,signonRealm,username,passwordEnc,ts,existingById.id);
          return {id:existingById.id,origin,username,updated:true};
        }
      }
      const existing=get('SELECT id FROM saved_logins WHERE profile_id=? AND origin=? AND username=? AND never_save=0',pid,origin,username);
      if(existing){
        run('UPDATE saved_logins SET password_enc=?,signon_realm=?,updated_at=?,deleted_at=NULL WHERE id=?',passwordEnc,signonRealm,ts,existing.id);
        return {id:existing.id,origin,username,updated:true};
      }
      const id=randomUUID();
      run('INSERT INTO saved_logins(id,profile_id,origin,signon_realm,username,password_enc,never_save,created_at,updated_at) VALUES (?,?,?,?,?,?,0,?,?)',id,pid,origin,signonRealm,username,passwordEnc,ts,ts);
      return {id,origin,username,updated:false};
    }),
    loginTouch:args=>transaction(()=>{
      const pid=profileIdOf(args),id=typeof args?.id==='string'?args.id.trim():'';
      if(!id)return false;
      const ts=Date.now();
      run('UPDATE saved_logins SET times_used=times_used+1,last_used_at=?,updated_at=? WHERE id=? AND profile_id=?',ts,ts,id,pid);
      return true;
    }),
    loginNeverSave:args=>transaction(()=>{
      const pid=profileIdOf(args),origin=typeof args?.origin==='string'?args.origin.trim().slice(0,500):'';
      if(!origin)throw new Error('无效站点');
      const ts=Date.now();
      const existing=get('SELECT id FROM saved_logins WHERE profile_id=? AND origin=? AND never_save=1',pid,origin);
      if(existing){run('UPDATE saved_logins SET updated_at=?,deleted_at=NULL WHERE id=?',ts,existing.id);return existing.id;}
      const id=randomUUID();
      run('INSERT INTO saved_logins(id,profile_id,origin,signon_realm,username,password_enc,never_save,created_at,updated_at) VALUES (?,?,?,?,?,?,1,?,?)',id,pid,origin,origin,`__never__:${id}`,'',ts,ts);
      return id;
    }),
    loginNeverCheck:args=>{
      const pid=profileIdOf(args),origin=typeof args?.origin==='string'?args.origin.trim():'';
      if(!origin)return false;
      return !!get('SELECT id FROM saved_logins WHERE profile_id=? AND origin=? AND never_save=1 AND deleted_at IS NULL',pid,origin);
    },
    loginRemove:args=>transaction(()=>{
      const pid=profileIdOf(args),id=typeof args?.id==='string'?args.id.trim():'';
      if(!id)throw new Error('无效凭据 ID');
      run('DELETE FROM saved_logins WHERE id=? AND profile_id=?',id,pid);
      return true;
    }),
    bookmarkList:args=>{
      const pid=profileIdOf(args),query=typeof args.query==='string'?args.query.trim():'';
      if(query.length>1000)throw new Error('无效搜索词');
      defaultFoldersFor(pid);
      const folderId=typeof args.folderId==='string'?args.folderId.trim():'';
      const folders=all('SELECT id,name,parent_id AS parentId,created_at AS createdAt FROM bookmark_folders WHERE profile_id=? AND deleted_at IS NULL ORDER BY created_at ASC,name ASC',pid);
      let items;
      if(query)items=all('SELECT id,url,title,folder_id AS folderId,created_at AS createdAt FROM bookmarks WHERE profile_id=? AND deleted_at IS NULL AND (instr(lower(title),lower(?))>0 OR instr(lower(url),lower(?))>0) ORDER BY created_at DESC',pid,query,query);
      else if(folderId)items=all('SELECT id,url,title,folder_id AS folderId,created_at AS createdAt FROM bookmarks WHERE profile_id=? AND deleted_at IS NULL AND folder_id=? ORDER BY created_at DESC',pid,folderId);
      else items=all('SELECT id,url,title,folder_id AS folderId,created_at AS createdAt FROM bookmarks WHERE profile_id=? AND deleted_at IS NULL ORDER BY created_at DESC',pid);
      return {folders,items};
    },
    bookmarkToggle:args=>transaction(()=>{
      const pid=profileIdOf(args),url=validHttpUrl(args.url);
      defaultFoldersFor(pid);
      const existing=get('SELECT id FROM bookmarks WHERE profile_id=? AND url=?',pid,url);
      if(existing){run('DELETE FROM bookmarks WHERE id=?',existing.id);return {bookmarked:false};}
      const title=typeof args.title==='string'&&args.title.trim()?args.title.trim().slice(0,300):url;
      const defId=defaultFolderId(pid);
      const folderId=typeof args.folderId==='string'&&get('SELECT id FROM bookmark_folders WHERE id=? AND profile_id=?',args.folderId,pid)?args.folderId:defId;
      const ts=Date.now();
      run('INSERT INTO bookmarks(id,profile_id,url,title,created_at,folder_id,updated_at) VALUES (?,?,?,?,?,?,?)',randomUUID(),pid,url,title,ts,folderId,ts);
      return {bookmarked:true,title,folderId};
    }),
    bookmarkSave:args=>transaction(()=>{
      const pid=profileIdOf(args),url=validHttpUrl(args.url);
      defaultFoldersFor(pid);
      const title=typeof args.title==='string'&&args.title.trim()?args.title.trim().slice(0,300):url;
      const defId=defaultFolderId(pid);
      const folderId=typeof args.folderId==='string'&&get('SELECT id FROM bookmark_folders WHERE id=? AND profile_id=?',args.folderId,pid)?args.folderId:undefined;
      const ts=Date.now();
      if(folderId)run('INSERT INTO bookmarks(id,profile_id,url,title,created_at,folder_id,updated_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT(profile_id,url) DO UPDATE SET title=excluded.title,folder_id=excluded.folder_id,updated_at=excluded.updated_at,deleted_at=NULL',randomUUID(),pid,url,title,ts,folderId,ts);
      else run('INSERT INTO bookmarks(id,profile_id,url,title,created_at,folder_id,updated_at) VALUES (?,?,?,?,?,?,?) ON CONFLICT(profile_id,url) DO UPDATE SET title=excluded.title,updated_at=excluded.updated_at,deleted_at=NULL',randomUUID(),pid,url,title,ts,defId,ts);
      return {bookmarked:true,title,folderId:folderId??get('SELECT folder_id AS folderId FROM bookmarks WHERE profile_id=? AND url=?',pid,url)?.folderId??defId};
    }),
    bookmarkGet:args=>{
      const pid=profileIdOf(args),url=validHttpUrl(args.url);
      return get('SELECT id,url,title,folder_id AS folderId FROM bookmarks WHERE profile_id=? AND url=? AND deleted_at IS NULL',pid,url)??null;
    },
    bookmarkMove:args=>transaction(()=>{
      const pid=profileIdOf(args);
      if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效书签 ID');
      if(typeof args.folderId!=='string'||!get('SELECT id FROM bookmark_folders WHERE id=? AND profile_id=?',args.folderId,pid))throw new Error('目标文件夹不存在');
      run('UPDATE bookmarks SET folder_id=?,updated_at=? WHERE id=? AND profile_id=?',args.folderId,Date.now(),args.id,pid);return true;
    }),
    bookmarkFolderCreate:args=>transaction(()=>{
      const pid=profileIdOf(args),name=typeof args.name==='string'?args.name.trim().slice(0,120):'';
      if(!name)throw new Error('请输入文件夹名称');
      defaultFoldersFor(pid);
      const defId=defaultFolderId(pid);
      const parentId=typeof args.parentId==='string'&&get('SELECT id FROM bookmark_folders WHERE id=? AND profile_id=?',args.parentId,pid)?args.parentId:defId;
      const id=randomUUID(),ts=Date.now();
      run('INSERT INTO bookmark_folders(id,profile_id,name,parent_id,created_at,updated_at) VALUES (?,?,?,?,?,?)',id,pid,name,parentId,ts,ts);
      return {id,name,parentId};
    }),
    bookmarkFolderRename:args=>transaction(()=>{
      const pid=profileIdOf(args);
      if(typeof args.id!=='string'||!args.id||args.id==='bar'||args.id==='other'||args.id===defaultFolderId(pid)||args.id===otherFolderId(pid))throw new Error('默认文件夹不能重命名');
      const name=typeof args.name==='string'?args.name.trim().slice(0,120):'';
      if(!name)throw new Error('请输入文件夹名称');
      run('UPDATE bookmark_folders SET name=?,updated_at=? WHERE id=? AND profile_id=?',name,Date.now(),args.id,pid);return true;
    }),
    bookmarkFolderRemove:args=>transaction(()=>{
      const pid=profileIdOf(args);
      if(typeof args.id!=='string'||!args.id||args.id==='bar'||args.id==='other'||args.id===defaultFolderId(pid)||args.id===otherFolderId(pid))throw new Error('默认文件夹不能删除');
      if(args.onlyIfEmpty&&(get('SELECT 1 FROM bookmarks WHERE folder_id=? AND profile_id=?',args.id,pid)||get('SELECT 1 FROM bookmark_folders WHERE parent_id=? AND profile_id=?',args.id,pid)))return false;
      const queue=[args.id],visited=new Set<string>(),toDelete:string[]=[];
      while(queue.length){
        const cur=queue.shift()!;
        if(visited.has(cur))continue;
        visited.add(cur);toDelete.push(cur);
        for(const child of all('SELECT id FROM bookmark_folders WHERE parent_id=? AND profile_id=?',cur,pid))if(!visited.has(child.id))queue.push(child.id);
      }
      for(const fid of toDelete){run('DELETE FROM bookmarks WHERE folder_id=? AND profile_id=?',fid,pid);run('DELETE FROM bookmark_folders WHERE id=? AND profile_id=?',fid,pid);}
      return true;
    }),
    bookmarkRemove:args=>transaction(()=>{if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效书签 ID');const pid=profileIdOf(args);if(pid)run('DELETE FROM bookmarks WHERE id=? AND profile_id=?',args.id,pid);else run('DELETE FROM bookmarks WHERE id=?',args.id);return true;}),
    omniboxSuggest:args=>{
      const pid=profileIdOf(args),q=typeof args.query==='string'?args.query.trim():'';
      if(q.length>1000)throw new Error('无效搜索词');
      if(!q)return {
        searchHistory:all('SELECT id,query,engine_id AS engineId,count,searched_at AS searchedAt FROM search_history WHERE profile_id=? AND deleted_at IS NULL ORDER BY count DESC,searched_at DESC LIMIT 10',pid),
        bookmarks:all('SELECT url,title,created_at AS createdAt FROM bookmarks WHERE profile_id=? AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 10',pid),
        history:all('SELECT id,url,title,visit_count AS visitCount,typed_count AS typedCount,visited_at AS visitedAt FROM browser_history WHERE profile_id=? AND deleted_at IS NULL ORDER BY (typed_count*4+visit_count) DESC,visited_at DESC LIMIT 20',pid)
      };
      const qLower=q.toLowerCase();
      const escLike=qLower.replace(/[\\%_]/g,'\\$&');
      const likePrefix=`${escLike}%`,likeContains=`%${escLike}%`;
      const mergeUnique=(primary:any[],fallback:any[],keyOf:(r:any)=>string,cap:number)=>{
        const out=[...primary],seen=new Set(primary.map(keyOf));
        for(const row of fallback){
          if(out.length>=cap)break;
          const k=keyOf(row);
          if(!seen.has(k)){seen.add(k);out.push(row);}
        }
        return out;
      };
      const matchedSearches=all("SELECT id,query,engine_id AS engineId,count,searched_at AS searchedAt FROM search_history WHERE profile_id=? AND deleted_at IS NULL AND LOWER(query) LIKE ? ESCAPE '\\' ORDER BY CASE WHEN LOWER(query)=? THEN 0 WHEN LOWER(query) LIKE ? ESCAPE '\\' THEN 1 ELSE 2 END,count DESC,searched_at DESC LIMIT 50",pid,likeContains,qLower,likePrefix);
      const fuzzySearches=matchedSearches.length<50?all('SELECT id,query,engine_id AS engineId,count,searched_at AS searchedAt FROM search_history WHERE profile_id=? AND deleted_at IS NULL ORDER BY count DESC,searched_at DESC LIMIT 30',pid):[];
      const matchedBookmarks=all("SELECT url,title,created_at AS createdAt FROM bookmarks WHERE profile_id=? AND deleted_at IS NULL AND (LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(url) LIKE ? ESCAPE '\\') ORDER BY CASE WHEN LOWER(title)=? OR LOWER(url)=? THEN 0 WHEN LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(url) LIKE ? ESCAPE '\\' THEN 1 ELSE 2 END,created_at DESC LIMIT 50",pid,likeContains,likeContains,qLower,qLower,likePrefix,likePrefix);
      const fuzzyBookmarks=matchedBookmarks.length<50?all('SELECT url,title,created_at AS createdAt FROM bookmarks WHERE profile_id=? AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 30',pid):[];
      const matchedHistory=all("SELECT id,url,title,visit_count AS visitCount,typed_count AS typedCount,visited_at AS visitedAt FROM browser_history WHERE profile_id=? AND deleted_at IS NULL AND (LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(url) LIKE ? ESCAPE '\\') ORDER BY CASE WHEN LOWER(title)=? OR LOWER(url)=? THEN 0 WHEN LOWER(title) LIKE ? ESCAPE '\\' OR LOWER(url) LIKE ? ESCAPE '\\' THEN 1 ELSE 2 END,(typed_count*4+visit_count) DESC,visited_at DESC LIMIT 60",pid,likeContains,likeContains,qLower,qLower,likePrefix,likePrefix);
      const fuzzyHistory=matchedHistory.length<60?all('SELECT id,url,title,visit_count AS visitCount,typed_count AS typedCount,visited_at AS visitedAt FROM browser_history WHERE profile_id=? AND deleted_at IS NULL ORDER BY (typed_count*4+visit_count) DESC,visited_at DESC LIMIT 30',pid):[];
      return {
        searchHistory:mergeUnique(matchedSearches,fuzzySearches,r=>String(r.id??r.query),50),
        bookmarks:mergeUnique(matchedBookmarks,fuzzyBookmarks,r=>String(r.url),50),
        history:mergeUnique(matchedHistory,fuzzyHistory,r=>String(r.id??r.url),60)
      };
    },
  };
}
