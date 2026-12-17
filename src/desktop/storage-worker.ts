import {parentPort,workerData} from 'node:worker_threads';
import {DatabaseSync} from 'node:sqlite';
import {randomUUID,createHash} from 'node:crypto';
import {repair} from './repository.js';
import {DEFAULT_EXECUTION_LIMITS,emptyData,type Data} from './data-validation.js';

const db=new DatabaseSync(workerData.file);
const parse=(row:any)=>row?JSON.parse(row.body):null;
const get=(sql:string,...args:any[])=>db.prepare(sql).get(...args) as any;
const all=(sql:string,...args:any[])=>db.prepare(sql).all(...args) as any[];
const run=(sql:string,...args:any[])=>db.prepare(sql).run(...args);
function transaction<T>(fn:()=>T):T{db.exec('BEGIN IMMEDIATE');try{const result=fn();db.exec('COMMIT');return result;}catch(error){try{db.exec('ROLLBACK');}catch{}throw error;}}
function meta(key:string,fallback:any=null){return parse(get('SELECT body FROM metadata WHERE key=?',key))??fallback;}
function setMeta(key:string,value:any){run('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET body=excluded.body',key,JSON.stringify(value));}
const searchKeyProviders=['tavily','bocha','serper'];
const searchProviders=[...searchKeyProviders,'searxng'];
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
function loadExecutionLimits(){
  const loaded=meta('executionLimits',null);
  if(!loaded||typeof loaded!=='object')return {...DEFAULT_EXECUTION_LIMITS};
  if(loaded.maxActiveMs===900000&&loaded.maxModelRequests===100){
    const migrated={...loaded,maxActiveMs:0,maxModelRequests:0};
    setMeta('executionLimits',migrated);
    return migrated;
  }
  return loaded;
}
function config(){const data=emptyData();for(const [key,table] of [['models','models'],['skills','skills'],['mcp','mcp_servers']] as const)data.settings[key]=all(`SELECT body FROM ${table} ORDER BY position`).map(parse);data.settings.selectedModel=meta('selectedModel','');data.settings.approvalMode=meta('approvalMode','approval');data.settings.toolLimits=meta('toolLimits',{});data.settings.executionLimits=loadExecutionLimits();data.secrets=Object.fromEntries(all('SELECT key,body FROM credentials').map(r=>[r.key,JSON.parse(r.body)]));return data;}
function saveConfig(data:Data){
  for(const [key,table] of [['models','models'],['skills','skills'],['mcp','mcp_servers']] as const){const entries=data.settings[key];for(const row of all(`SELECT id FROM ${table}`))if(!entries.some(v=>v.id===row.id))run(`DELETE FROM ${table} WHERE id=?`,row.id);entries.forEach((v,i)=>run(`INSERT INTO ${table} VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET position=excluded.position,body=excluded.body WHERE position<>excluded.position OR body<>excluded.body`,v.id,i,JSON.stringify(v)));}
  for(const row of all('SELECT key FROM credentials'))if(!(row.key in data.secrets))run('DELETE FROM credentials WHERE key=?',row.key);
  for(const [key,value] of Object.entries(data.secrets))run('INSERT INTO credentials VALUES (?,?) ON CONFLICT(key) DO UPDATE SET body=excluded.body WHERE body<>excluded.body',key,JSON.stringify(value));
  setMeta('selectedModel',data.settings.selectedModel);
  setMeta('approvalMode',data.settings.approvalMode??'approval');
  setMeta('toolLimits',data.settings.toolLimits??{});
  setMeta('executionLimits',data.settings.executionLimits);
}
function chat(id:string){const value=parse(get('SELECT body FROM conversations WHERE id=?',id));return value?{...value,messages:all('SELECT body FROM messages WHERE chat_id=? ORDER BY position',id).map(parse),traces:all('SELECT body FROM traces WHERE chat_id=? ORDER BY position',id).map(parse)}:null;}
function saveRows(table:'messages'|'traces',id:string,values:any[]){
  const previous=new Map(all(`SELECT position,body FROM ${table} WHERE chat_id=?`,id).map(row=>[row.position,row.body]));
  values.forEach((v,i)=>{const body=JSON.stringify(v);if(previous.get(i)!==body)run(`INSERT INTO ${table}(id,chat_id,position,body) VALUES (?,?,?,?) ON CONFLICT(chat_id,position) DO UPDATE SET body=excluded.body`,randomUUID(),id,i,body);});
  run(`DELETE FROM ${table} WHERE chat_id=? AND position>=?`,id,values.length);
}
function saveChat(value:any){const {messages,traces,...summary}=value;run('INSERT INTO conversations VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET updated=excluded.updated,body=excluded.body WHERE updated<>excluded.updated OR body<>excluded.body',value.id,value.updated??0,JSON.stringify(summary));saveRows('messages',value.id,messages);saveRows('traces',value.id,traces);}
function saveRun(value:any){run('INSERT INTO runs VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET chat_id=excluded.chat_id,created=excluded.created,body=excluded.body',value.runId,value.chatId??'',value.created??0,JSON.stringify(value));}
function profileIdOf(args:any){return typeof args?.profileId==='string'?args.profileId.trim():'';}
function defaultFoldersFor(profileId:string){
  const now=Date.now();
  const barId=profileId?`${profileId}:bar`:'bar';
  const otherId=profileId?`${profileId}:other`:'other';
  run('INSERT OR IGNORE INTO bookmark_folders(id,profile_id,name,parent_id,created_at,updated_at) VALUES (?,?,?,?,?,?),(?,?,?,?,?,?)',barId,profileId,'书签栏','',0,now,otherId,profileId,'其他书签','',1,now);
  return {barId,otherId};
}
function defaultFolderId(profileId:string){return profileId?`${profileId}:bar`:'bar';}
function otherFolderId(profileId:string){return profileId?`${profileId}:other`:'other';}
function tabs(profileId=''){return {urls:all('SELECT url FROM browser_tabs WHERE profile_id=? ORDER BY position',profileId).map(row=>row.url),active:meta(profileId?`activeTab:${profileId}`:'activeTab',0)};}
function tabItems(args?:any){const pid=profileIdOf(args);return {items:all('SELECT url,chat_id AS chatId,side_open AS sideOpen FROM browser_tabs WHERE profile_id=? ORDER BY position',pid).map((row:any)=>({url:row.url,chatId:row.chatId||'',sideOpen:!!row.sideOpen})),active:meta(pid?`activeTab:${pid}`:'activeTab',0)};}
function saveTabs(value:any){
  const pid=profileIdOf(value);
  run('DELETE FROM browser_tabs WHERE profile_id=?',pid);
  const items=Array.isArray(value.items)?value.items:(value.urls??[]).map((url:string)=>({url,chatId:'',sideOpen:false}));
  items.forEach((item:any,i:number)=>run('INSERT INTO browser_tabs(profile_id,position,url,chat_id,side_open) VALUES (?,?,?,?,?)',pid,i,String(item.url??''),String(item.chatId??''),item.sideOpen?1:0));
  setMeta(pid?`activeTab:${pid}`:'activeTab',value.active??0);
}
function exportData(){const data=config();data.chats=all('SELECT id FROM conversations ORDER BY rowid').map(row=>chat(row.id));data.runs=all('SELECT body FROM runs ORDER BY rowid').map(parse);return data;}
function canonical(value:any):any{return Array.isArray(value)?value.map(canonical):value&&typeof value==='object'?Object.fromEntries(Object.keys(value).sort().map(key=>[key,canonical(value[key])])):value;}
const digest=(value:any)=>createHash('sha256').update(JSON.stringify(canonical(value))).digest('hex');
function check(full=false){const result=get(full?'PRAGMA integrity_check':'PRAGMA quick_check');if(Object.values(result)[0]!=='ok'||all('PRAGMA foreign_key_check').length)throw new Error('数据库完整性校验失败');}
function recover(args?:{runId?:string}){transaction(()=>{
  const data=emptyData();
  if(typeof args?.runId==='string'&&args.runId){
    const target=parse(get("SELECT body FROM runs WHERE id=? AND status IN ('pending','running','waiting_permission','waiting_user')",args.runId));
    if(!target)return;
    data.runs=[target];
    const targetChat=target.chatId?chat(target.chatId):null;
    if(targetChat)data.chats=[targetChat];
  }else{
    data.runs=all("SELECT body FROM runs WHERE status IN ('pending','running','waiting_permission','waiting_user')").map(parse);
    const ids=new Set<string>(data.runs.map(value=>value.chatId));
    for(const row of all("SELECT DISTINCT chat_id FROM messages WHERE json_type(body,'$.tool_calls')='array' UNION SELECT DISTINCT chat_id FROM traces WHERE json_extract(body,'$.status')='执行中'"))ids.add(row.chat_id);
    data.chats=[...ids].map(id=>chat(id)).filter(Boolean);
  }
  repair(data);
  data.runs.forEach(saveRun);data.chats.forEach(saveChat);
});}
function list(table:'conversations'|'runs',args:any){
  if(table==='conversations')return listChats(args);
  const column=table==='runs'?'created':'updated';const cursor=args.cursor;let condition='',params:any[]=[];
  if(cursor){if(!Array.isArray(cursor)||cursor.length!==2||!Number.isFinite(cursor[0])||typeof cursor[1]!=='string')throw new Error('无效分页游标');condition=`WHERE (${column}<? OR (${column}=? AND id<?))`;params=[cursor[0],cursor[0],cursor[1]];}
  const rows=all(`SELECT id,${column},body FROM ${table} ${condition} ORDER BY ${column} DESC,id DESC LIMIT 51`,...params),page=rows.slice(0,50),last=page.at(-1);
  return {items:page.map(parse),nextCursor:rows.length>50?[last[column],last.id]:null};
}
function listChats(args:any){
  const query=args.query??'';
  if(typeof query!=='string'||query.length>1000)throw new Error('无效搜索词');
  const q=query.trim();
  const conditions:string[]=[];
  const params:any[]=[];
  if(q){
    conditions.push(`(instr(lower(c.title),lower(?))>0 OR instr(lower(coalesce(json_extract(c.body,'$.sourceUrl'),'')),lower(?))>0 OR EXISTS (SELECT 1 FROM messages m WHERE m.chat_id=c.id AND instr(lower(coalesce(json_extract(m.body,'$.content'),'')),lower(?))>0))`);
    params.push(q,q,q);
  }else{
    conditions.push('1=1');
  }
  if(typeof args.profileId==='string'&&args.profileId.trim()){
    conditions.push("coalesce(json_extract(c.body,'$.profileId'),'')=?");
    params.push(args.profileId.trim());
  }
  if(typeof args.origin==='string'&&args.origin.trim()){
    conditions.push("json_extract(c.body,'$.sourceOrigin')=?");
    params.push(args.origin.trim());
  }
  const cursor=args.cursor;
  if(cursor!==undefined&&cursor!==null){
    if(!Array.isArray(cursor)||cursor.length!==3||![0,1].includes(cursor[0])||!Number.isFinite(cursor[1])||typeof cursor[2]!=='string')throw new Error('无效分页游标');
    conditions.push('(coalesce(p.pinned,0),c.updated,c.id)<(?,?,?)');params.push(...cursor);
  }
  const rows=all(`SELECT c.id,c.updated,c.body,coalesce(p.pinned,0) AS pinned FROM conversations c LEFT JOIN conversation_pins p ON p.chat_id=c.id WHERE ${conditions.join(' AND ')} ORDER BY pinned DESC,c.updated DESC,c.id DESC LIMIT 51`,...params),page=rows.slice(0,50),last=page.at(-1);
  return {items:page.map(r=>({...parse(r),pinned:!!r.pinned})),nextCursor:rows.length>50?[last.pinned,last.updated,last.id]:null};
}
function pageRows(table:'messages'|'traces',id:string,before:any){
  if(before!==undefined&&(!Number.isSafeInteger(before)||before<0))throw new Error('无效消息游标');
  const rows=all(`SELECT id,position,body FROM ${table} WHERE chat_id=? AND position<? ORDER BY position DESC LIMIT 101`,id,before??Number.MAX_SAFE_INTEGER);
  const page=rows.slice(0,100).reverse();
  if(table==='messages'&&page.length){
    const runId=parse(page[0]).runId;
    if(runId){
      const earlier=all("SELECT id,position,body FROM messages WHERE chat_id=? AND position<? AND json_extract(body,'$.runId')=? ORDER BY position",id,page[0].position,runId);
      page.unshift(...earlier);
    }
  }
  const items=page.map(row=>({...parse(row),_id:row.id,_position:row.position}));
  if(table==='traces'&&items.length){
    const positions=new Map(all(`SELECT m.position,json_extract(c.value,'$.id') AS call_id FROM messages m,json_each(m.body,'$.tool_calls') c WHERE m.chat_id=? AND json_extract(c.value,'$.id') IN (SELECT value FROM json_each(?))`,id,JSON.stringify(items.map(item=>item.id))).map(row=>[row.call_id,row.position]));
    for(const item of items)item.messagePosition=positions.get(item.id)??null;
  }
  return {items,nextCursor:rows.length>100&&page[0]?.position>0?page[0].position:null};
}

function linkedTraces(id:string,messages:any[]){
  const ids=messages.flatMap(message=>(message.tool_calls??[]).map((call:any)=>call.id));
  if(!ids.length)return [];
  return all(`SELECT id,position,body FROM traces WHERE chat_id=? AND json_extract(body,'$.id') IN (SELECT value FROM json_each(?)) ORDER BY position`,id,JSON.stringify(ids)).map(row=>({...parse(row),_id:row.id,_position:row.position}));
}
function validHttpUrl(value:unknown){
  if(typeof value!=='string'||!value.trim()||value.length>2048)throw new Error('无效网址');
  const url=new URL(value.trim());
  if(!['http:','https:'].includes(url.protocol))throw new Error('仅支持 HTTP(S) 网址');
  return url.href;
}

function removeConversations(args:any){
  const scope=profileIdOf(args);
  const owner="coalesce(json_extract(body,'$.profileId'),'')";
  let ids:string[];
  if(args.all===true){
    ids=all(`SELECT id FROM conversations WHERE ${owner}=?`,scope).map(row=>row.id);
  }else{
    const requested=Array.isArray(args.ids)?[...new Set(args.ids)]:[];
    if(!requested.length||requested.length>500||requested.some(id=>typeof id!=='string'||!id||id.length>100))throw new Error('无效对话 ID 列表');
    const matches=all(`SELECT id,${owner} AS profileId FROM conversations WHERE id IN (SELECT value FROM json_each(?))`,JSON.stringify(requested));
    if(matches.some(row=>row.profileId!==scope))throw new Error('不能删除其他身份的对话');
    ids=matches.map(row=>row.id);
  }
  for(const id of ids){
    run('DELETE FROM runs WHERE chat_id=?',id);
    run('DELETE FROM conversations WHERE id=?',id);
    run("UPDATE browser_tabs SET chat_id='' WHERE profile_id=? AND chat_id=?",scope,id);
  }
  if(ids.includes(meta('activeChat',''))){
    setMeta('activeChat',get(`SELECT id FROM conversations WHERE ${owner}=? ORDER BY updated DESC,id DESC LIMIT 1`,scope)?.id??'');
  }
  return ids;
}

const methods:Record<string,(args:any)=>any>={
  open(){const version=get('PRAGMA user_version').user_version;if(version>5)throw new Error('数据库版本高于当前程序支持版本');
    if(version===0){if(all("SELECT name FROM sqlite_master WHERE type='table'").length)throw new Error('数据库结构无法识别');transaction(()=>{db.exec(`
      CREATE TABLE metadata(key TEXT PRIMARY KEY,body TEXT NOT NULL);
      CREATE TABLE models(id TEXT PRIMARY KEY,position INTEGER NOT NULL,body TEXT NOT NULL CHECK(json_valid(body)),name TEXT GENERATED ALWAYS AS(json_extract(body,'$.name')),model TEXT GENERATED ALWAYS AS(json_extract(body,'$.model')),base_url TEXT GENERATED ALWAYS AS(json_extract(body,'$.baseURL')));
      CREATE TABLE skills(id TEXT PRIMARY KEY,position INTEGER NOT NULL,body TEXT NOT NULL);
      CREATE TABLE mcp_servers(id TEXT PRIMARY KEY,position INTEGER NOT NULL,body TEXT NOT NULL);
      CREATE TABLE credentials(key TEXT PRIMARY KEY,body TEXT NOT NULL);
      CREATE TABLE conversations(id TEXT PRIMARY KEY,updated INTEGER NOT NULL,body TEXT NOT NULL CHECK(json_valid(body)),title TEXT GENERATED ALWAYS AS(json_extract(body,'$.title')),model_id TEXT GENERATED ALWAYS AS(json_extract(body,'$.modelId')));
      CREATE INDEX conversations_updated ON conversations(updated DESC,id DESC);
      CREATE TABLE messages(id TEXT PRIMARY KEY,chat_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,position INTEGER NOT NULL,body TEXT NOT NULL,UNIQUE(chat_id,position));
      CREATE TABLE traces(id TEXT PRIMARY KEY,chat_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,position INTEGER NOT NULL,body TEXT NOT NULL,UNIQUE(chat_id,position));
      CREATE TABLE runs(id TEXT PRIMARY KEY,chat_id TEXT NOT NULL,created INTEGER NOT NULL,body TEXT NOT NULL CHECK(json_valid(body)),status TEXT GENERATED ALWAYS AS(json_extract(body,'$.status')),model_id TEXT GENERATED ALWAYS AS(json_extract(body,'$.modelId')),checkpoint INTEGER GENERATED ALWAYS AS(json_extract(body,'$.checkpoint')));
      CREATE INDEX runs_created ON runs(created DESC,id DESC);
      CREATE INDEX runs_chat ON runs(chat_id);
      CREATE INDEX runs_status ON runs(status);
      CREATE TABLE browser_tabs(position INTEGER PRIMARY KEY,url TEXT NOT NULL);
      PRAGMA user_version=1;`);});}
    if(version<2)transaction(()=>{db.exec('CREATE TABLE conversation_pins(chat_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,pinned INTEGER NOT NULL DEFAULT 1 CHECK(pinned=1)); PRAGMA user_version=2;');});
    if(version<3)transaction(()=>{db.exec(`
      CREATE TABLE IF NOT EXISTS browser_history(id TEXT PRIMARY KEY,url TEXT NOT NULL UNIQUE,title TEXT NOT NULL,visited_at INTEGER NOT NULL,visit_count INTEGER NOT NULL DEFAULT 1);
      CREATE INDEX IF NOT EXISTS browser_history_visited ON browser_history(visited_at DESC);
      CREATE TABLE IF NOT EXISTS bookmarks(id TEXT PRIMARY KEY,url TEXT NOT NULL UNIQUE,title TEXT NOT NULL,created_at INTEGER NOT NULL);
      CREATE INDEX IF NOT EXISTS bookmarks_created ON bookmarks(created_at DESC);
      PRAGMA user_version=3;`);});
    if(version<4)transaction(()=>{
      db.exec(`
        CREATE TABLE IF NOT EXISTS bookmark_folders(id TEXT PRIMARY KEY,name TEXT NOT NULL,parent_id TEXT NOT NULL DEFAULT '',created_at INTEGER NOT NULL);
        INSERT OR IGNORE INTO bookmark_folders(id,name,parent_id,created_at) VALUES ('bar','书签栏','',0),('other','其他书签','',1);
        PRAGMA user_version=4;`);
      if(!all('PRAGMA table_info(bookmarks)').some((c:any)=>c.name==='folder_id'))db.exec("ALTER TABLE bookmarks ADD COLUMN folder_id TEXT NOT NULL DEFAULT 'bar'");
    });
    const tabCols=all('PRAGMA table_info(browser_tabs)').map((c:any)=>c.name);
    if(!tabCols.includes('chat_id')||!tabCols.includes('side_open'))transaction(()=>{
      if(!tabCols.includes('chat_id'))db.exec("ALTER TABLE browser_tabs ADD COLUMN chat_id TEXT NOT NULL DEFAULT ''");
      if(!tabCols.includes('side_open'))db.exec('ALTER TABLE browser_tabs ADD COLUMN side_open INTEGER NOT NULL DEFAULT 0');
    });
    if(version<5)transaction(()=>{
      db.exec(`
        CREATE TABLE IF NOT EXISTS profiles(
          id TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          type TEXT NOT NULL DEFAULT 'local',
          avatar_color TEXT NOT NULL DEFAULT '#2f6f4e',
          partition_name TEXT NOT NULL UNIQUE,
          cloud_account_id TEXT NOT NULL DEFAULT '',
          sync_enabled INTEGER NOT NULL DEFAULT 0,
          sync_cursor TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL,
          deleted_at INTEGER
        );
        CREATE TABLE IF NOT EXISTS search_history(
          id TEXT PRIMARY KEY,
          profile_id TEXT NOT NULL DEFAULT '',
          query TEXT NOT NULL,
          engine_id TEXT NOT NULL DEFAULT 'bing',
          searched_at INTEGER NOT NULL,
          count INTEGER NOT NULL DEFAULT 1,
          updated_at INTEGER NOT NULL DEFAULT 0,
          deleted_at INTEGER
        );
        CREATE INDEX IF NOT EXISTS search_history_profile ON search_history(profile_id,searched_at DESC);
      `);
      const histCols=all('PRAGMA table_info(browser_history)').map((c:any)=>c.name);
      if(!histCols.includes('profile_id')){
        db.exec(`
          CREATE TABLE browser_history_v5(
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL,
            title TEXT NOT NULL,
            visited_at INTEGER NOT NULL,
            visit_count INTEGER NOT NULL DEFAULT 1,
            typed_count INTEGER NOT NULL DEFAULT 0,
            last_transition TEXT NOT NULL DEFAULT 'link',
            updated_at INTEGER NOT NULL DEFAULT 0,
            deleted_at INTEGER,
            UNIQUE(profile_id,url)
          );
          INSERT INTO browser_history_v5(id,profile_id,url,title,visited_at,visit_count,typed_count,last_transition,updated_at)
          SELECT id,'',url,title,visited_at,visit_count,0,'link',visited_at FROM browser_history;
          DROP TABLE browser_history;
          ALTER TABLE browser_history_v5 RENAME TO browser_history;
          CREATE INDEX IF NOT EXISTS browser_history_visited ON browser_history(profile_id,visited_at DESC);
        `);
      }
      const bmCols=all('PRAGMA table_info(bookmarks)').map((c:any)=>c.name);
      if(!bmCols.includes('profile_id')){
        db.exec(`
          CREATE TABLE bookmarks_v5(
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL,
            title TEXT NOT NULL,
            folder_id TEXT NOT NULL DEFAULT 'bar',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL DEFAULT 0,
            deleted_at INTEGER,
            UNIQUE(profile_id,url)
          );
          INSERT INTO bookmarks_v5(id,profile_id,url,title,folder_id,created_at,updated_at)
          SELECT id,'',url,title,folder_id,created_at,created_at FROM bookmarks;
          DROP TABLE bookmarks;
          ALTER TABLE bookmarks_v5 RENAME TO bookmarks;
          CREATE INDEX IF NOT EXISTS bookmarks_created ON bookmarks(profile_id,created_at DESC);
        `);
      }
      const bfCols=all('PRAGMA table_info(bookmark_folders)').map((c:any)=>c.name);
      if(!bfCols.includes('profile_id')){
        db.exec(`
          ALTER TABLE bookmark_folders ADD COLUMN profile_id TEXT NOT NULL DEFAULT '';
          ALTER TABLE bookmark_folders ADD COLUMN updated_at INTEGER NOT NULL DEFAULT 0;
          ALTER TABLE bookmark_folders ADD COLUMN deleted_at INTEGER;
        `);
      }
      const btCols=all('PRAGMA table_info(browser_tabs)').map((c:any)=>c.name);
      if(!btCols.includes('profile_id')){
        db.exec(`
          CREATE TABLE browser_tabs_v5(
            profile_id TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL,
            url TEXT NOT NULL,
            chat_id TEXT NOT NULL DEFAULT '',
            side_open INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(profile_id,position)
          );
          INSERT INTO browser_tabs_v5(profile_id,position,url,chat_id,side_open)
          SELECT '',position,url,chat_id,side_open FROM browser_tabs;
          DROP TABLE browser_tabs;
          ALTER TABLE browser_tabs_v5 RENAME TO browser_tabs;
        `);
      }
      db.exec('PRAGMA user_version=5;');
    });
    db.exec(`
      CREATE TABLE IF NOT EXISTS saved_logins(
        id TEXT PRIMARY KEY,
        profile_id TEXT NOT NULL DEFAULT '',
        origin TEXT NOT NULL,
        signon_realm TEXT NOT NULL DEFAULT '',
        username TEXT NOT NULL,
        password_enc TEXT NOT NULL DEFAULT '',
        never_save INTEGER NOT NULL DEFAULT 0,
        times_used INTEGER NOT NULL DEFAULT 0,
        last_used_at INTEGER,
        sync_version INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL,
        deleted_at INTEGER,
        UNIQUE(profile_id,origin,username)
      );
      CREATE INDEX IF NOT EXISTS saved_logins_origin ON saved_logins(profile_id,origin);
      CREATE TABLE IF NOT EXISTS artifact_revisions(
        chat_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        position INTEGER NOT NULL,
        id TEXT NOT NULL UNIQUE,
        path TEXT NOT NULL,
        digest TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        PRIMARY KEY(chat_id,name,position)
      );
    `);
    const credentialStorageVersion=meta('credentialStorageVersion',0);
    if(![0,1,2].includes(credentialStorageVersion))throw new Error('凭据存储版本高于当前程序支持版本');
    check();return {initialized:meta('initialized',false),credentialStorageVersion};
  },
  initialize(args){return transaction(()=>{if(meta('initialized',false))throw new Error('数据库已经初始化');saveConfig(args.data);args.data.chats.forEach(saveChat);args.data.runs.forEach(saveRun);saveTabs(args.tabs);if(digest(exportData())!==digest(args.data)||digest(tabs())!==digest(args.tabs))throw new Error('迁移内容校验失败');check(true);setMeta('activeChat',get('SELECT id FROM conversations ORDER BY updated DESC,id DESC LIMIT 1')?.id??'');setMeta('pendingCleanup',args.cleanup);setMeta('credentialStorageVersion',2);setMeta('initialized',true);});},
  migrateCredentials(args){return transaction(()=>{if(![0,1].includes(meta('credentialStorageVersion',0)))throw new Error('凭据已迁移');saveConfig(args);setMeta('credentialStorageVersion',2);});},
  cleanup:()=>meta('pendingCleanup',[]),cleanupDone:()=>transaction(()=>setMeta('pendingCleanup',[])),
  config:()=>config(),saveConfig:args=>transaction(()=>saveConfig(args)),
  artifactRevisions:args=>all(
    'SELECT id,path,digest,created_at AS createdAt,position FROM artifact_revisions WHERE chat_id=? AND name=? ORDER BY position DESC',
    args.chatId,args.name,
  ),
  artifactRevisionCommit:args=>transaction(()=>{
    const prior=get('SELECT id,position FROM artifact_revisions WHERE chat_id=? AND name=? ORDER BY position DESC LIMIT 1',args.chatId,args.name);
    const existing=get('SELECT chat_id,name,digest FROM artifact_revisions WHERE id=?',args.id);
    if(existing){
      if(existing.chat_id!==args.chatId||existing.name!==args.name||existing.digest!==args.digest)throw new Error('修订记录不一致');
      return true;
    }
    if((prior?.id??null)!==args.expectedVersion)return false;
    run('INSERT INTO artifact_revisions VALUES (?,?,?,?,?,?,?)',args.chatId,args.name,(prior?.position??0)+1,args.id,args.path,args.digest,Date.now());
    return true;
  }),
  recover:(args)=>recover(args),tabs:(args)=>tabs(profileIdOf(args)),tabItems:(args)=>tabItems(args),saveTabs:args=>transaction(()=>saveTabs(args)),
  profileList:()=>all('SELECT id,name,type,avatar_color AS avatarColor,partition_name AS partitionName,cloud_account_id AS cloudAccountId,sync_enabled AS syncEnabled,created_at AS createdAt,updated_at AS updatedAt FROM profiles WHERE deleted_at IS NULL ORDER BY created_at ASC'),
  activeProfile:()=>{
    const id=meta('activeProfile','');
    if(!id)return null;
    return get('SELECT id,name,type,avatar_color AS avatarColor,partition_name AS partitionName,cloud_account_id AS cloudAccountId,sync_enabled AS syncEnabled,created_at AS createdAt,updated_at AS updatedAt FROM profiles WHERE id=? AND deleted_at IS NULL',id)??null;
  },
  profileCreate:args=>transaction(()=>{
    const id=randomUUID();
    const rawName=typeof args?.name==='string'?args.name.trim().slice(0,60):'';
    const name=rawName||id;
    const avatarColor=typeof args?.avatarColor==='string'&&/^#[0-9a-fA-F]{6}$/.test(args.avatarColor)?args.avatarColor:'#2f6f4e';
    const partitionName=`persist:browser-${id}`;
    const ts=Date.now();
    run('INSERT INTO profiles(id,name,type,avatar_color,partition_name,created_at,updated_at) VALUES (?,?,?,?,?,?,?)',id,name,'local',avatarColor,partitionName,ts,ts);
    defaultFoldersFor(id);
    setMeta('activeProfile',id);
    return {id,name,type:'local',avatarColor,partitionName,cloudAccountId:'',syncEnabled:0,createdAt:ts,updatedAt:ts};
  }),
  profileUpdate:args=>transaction(()=>{
    const id=profileIdOf(args)||String(args?.id??'').trim();
    if(!id)throw new Error('无效身份 ID');
    const row=get('SELECT id,name,avatar_color AS avatarColor FROM profiles WHERE id=? AND deleted_at IS NULL',id);
    if(!row)throw new Error('身份不存在');
    const name=typeof args?.name==='string'&&args.name.trim()?args.name.trim().slice(0,60):row.name;
    const avatarColor=typeof args?.avatarColor==='string'&&/^#[0-9a-fA-F]{6}$/.test(args.avatarColor)?args.avatarColor:row.avatarColor;
    const ts=Date.now();
    run('UPDATE profiles SET name=?,avatar_color=?,updated_at=? WHERE id=?',name,avatarColor,ts,id);
    return get('SELECT id,name,type,avatar_color AS avatarColor,partition_name AS partitionName,cloud_account_id AS cloudAccountId,sync_enabled AS syncEnabled,created_at AS createdAt,updated_at AS updatedAt FROM profiles WHERE id=?',id);
  }),
  profileSelect:args=>transaction(()=>{
    const id=typeof args?.id==='string'?args.id.trim():'';
    if(!id){setMeta('activeProfile','');return null;}
    const profile=get('SELECT id,name,type,avatar_color AS avatarColor,partition_name AS partitionName,cloud_account_id AS cloudAccountId,sync_enabled AS syncEnabled,created_at AS createdAt,updated_at AS updatedAt FROM profiles WHERE id=? AND deleted_at IS NULL',id);
    if(!profile)throw new Error('身份不存在');
    setMeta('activeProfile',id);
    return profile;
  }),
  profileDelete:args=>transaction(()=>{
    const id=typeof args?.id==='string'?args.id.trim():'';
    if(!id)throw new Error('无效身份 ID');
    const profile=get('SELECT id,partition_name AS partitionName FROM profiles WHERE id=? AND deleted_at IS NULL',id);
    if(!profile)throw new Error('身份不存在');
    const deletedChatIds=all("SELECT id FROM conversations WHERE coalesce(json_extract(body,'$.profileId'),'')=?",id).map((r:any)=>r.id);
    run('DELETE FROM browser_history WHERE profile_id=?',id);
    run('DELETE FROM search_history WHERE profile_id=?',id);
    run('DELETE FROM bookmarks WHERE profile_id=?',id);
    run('DELETE FROM bookmark_folders WHERE profile_id=?',id);
    run('DELETE FROM browser_tabs WHERE profile_id=?',id);
    run('DELETE FROM saved_logins WHERE profile_id=?',id);
    run("DELETE FROM runs WHERE coalesce(json_extract(body,'$.profileId'),'')=?",id);
    for(const cid of deletedChatIds){
      run('DELETE FROM runs WHERE chat_id=?',cid);
      run('DELETE FROM conversations WHERE id=?',cid);
    }
    run('DELETE FROM metadata WHERE key=?',`activeTab:${id}`);
    run('DELETE FROM profiles WHERE id=?',id);
    const next=get('SELECT id FROM profiles WHERE deleted_at IS NULL ORDER BY created_at ASC LIMIT 1')?.id??'';
    if(meta('activeProfile','')===id)setMeta('activeProfile',next);
    if(deletedChatIds.includes(meta('activeChat','')))setMeta('activeChat',next?get("SELECT id FROM conversations WHERE coalesce(json_extract(body,'$.profileId'),'')=? ORDER BY updated DESC,id DESC LIMIT 1",next)?.id??'':'');
    return {deletedId:id,deletedChatIds,partitionName:profile.partitionName,nextActiveProfileId:meta('activeProfile','')};
  }),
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
  selection:()=>meta('activeChat',''),select:args=>transaction(()=>{if(typeof args.id!=='string'||args.id.length>100)throw new Error('无效对话 ID');if(args.id&&!get('SELECT id FROM conversations WHERE id=?',args.id))throw new Error('对话不存在');setMeta('activeChat',args.id);}),
  chatList:args=>list('conversations',args),runList:args=>list('runs',args),
  pin:args=>transaction(()=>{
    if(typeof args.id!=='string'||!args.id||args.id.length>100||typeof args.pinned!=='boolean')throw new Error('无效置顶参数');
    if(!get('SELECT id FROM conversations WHERE id=?',args.id))throw new Error('对话不存在');
    if(args.pinned)run('INSERT INTO conversation_pins(chat_id) VALUES (?) ON CONFLICT DO NOTHING',args.id);
    else run('DELETE FROM conversation_pins WHERE chat_id=?',args.id);
    return true;
  }),
  chat:args=>{if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效对话 ID');return chat(args.id);},
  run:args=>{if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效任务 ID');return parse(get('SELECT body FROM runs WHERE id=?',args.id));},
  latestExecution:args=>{if(typeof args.chatId!=='string'||!args.chatId)return null;return parse(get('SELECT body FROM runs WHERE chat_id=? ORDER BY created DESC,rowid DESC LIMIT 1',args.chatId));},
  previousTaskState:args=>{if(typeof args.chatId!=='string'||!args.chatId)return null;const value=parse(get("SELECT body FROM runs WHERE chat_id=? AND json_type(body,'$.taskState')='object' AND (json_extract(body,'$.taskState.goal')<>'' OR json_extract(body,'$.taskState.currentStep')<>'' OR json_array_length(body,'$.taskState.completed')>0 OR json_array_length(body,'$.taskState.pending')>0 OR json_array_length(body,'$.taskState.blockers')>0) ORDER BY created DESC,rowid DESC LIMIT 1",args.chatId));const visualRun=parse(get("SELECT body FROM runs WHERE chat_id=? AND json_type(body,'$.visualState')='object' AND json_extract(body,'$.visualState.active')=1 ORDER BY created DESC,rowid DESC LIMIT 1",args.chatId));const recentRuns=all('SELECT body FROM runs WHERE chat_id=? ORDER BY created DESC,rowid DESC LIMIT 20',args.chatId).map(parse);const resolvedUncertainActions:Record<string,any>={};const appliedFingerprintsSet=new Set<string>();for(const r of [...recentRuns].reverse()){if(r?.resolvedUncertainActions&&typeof r.resolvedUncertainActions==='object'){for(const [k,v] of Object.entries(r.resolvedUncertainActions)){resolvedUncertainActions[k]=v;}}if(Array.isArray(r?.appliedActionFingerprints)){for(const fp of r.appliedActionFingerprints){if(typeof fp==='string'&&fp)appliedFingerprintsSet.add(fp);}}}const lastInterrupted=parse(get("SELECT body FROM runs WHERE chat_id=? AND status IN ('interrupted','failed','cancelled') ORDER BY created DESC,rowid DESC LIMIT 1",args.chatId));let uncertainActions:any[]=[];if(lastInterrupted?.runId){const traces=all('SELECT body FROM traces WHERE chat_id=? ORDER BY position DESC LIMIT 200',args.chatId).map(parse);uncertainActions=traces.filter((t:any)=>t&&t.runId===lastInterrupted.runId&&!resolvedUncertainActions[t.id]&&(t.resultState==='unknown'||t.effectCertainty==='unknown'||['running','timeout','interrupted'].includes(t.invocationStatus)||['超时、结果未知','已中断'].includes(t.status))).reverse().map((t:any)=>{const rec=t.uncertainRecord&&typeof t.uncertainRecord==='object'?t.uncertainRecord:null;return {id:t.id,runId:rec?.runId??t.runId??lastInterrupted.runId,profileId:rec?.profileId??lastInterrupted.profileId??'',name:t.name,source:rec?.source??'',argSummary:rec?.argSummary??'',target:rec?.target??null,fingerprint:rec?.fingerprint??'',detail:t.detail??'',status:t.invocationStatus??t.status,effectCertainty:t.effectCertainty??(t.resultState==='unknown'?'unknown':'')};});}const appliedActionFingerprints=[...appliedFingerprintsSet];if(!value&&!visualRun&&!uncertainActions.length&&!Object.keys(resolvedUncertainActions).length&&!appliedActionFingerprints.length)return null;return {runId:value?.runId??visualRun?.runId??lastInterrupted?.runId,updated:value?.updated??visualRun?.updated??lastInterrupted?.updated,state:value?.taskState??null,visualState:visualRun?.visualState??null,uncertainActions,resolvedUncertainActions,appliedActionFingerprints};},
  chatPage:args=>{if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效对话 ID');const value=parse(get('SELECT body FROM conversations WHERE id=?',args.id));if(!value)return null;const messages=pageRows('messages',args.id,args.messageBefore);return {...value,messages,traces:pageRows('traces',args.id,args.traceBefore),linkedTraces:linkedTraces(args.id,messages.items),turnRuns:all("SELECT body FROM runs WHERE chat_id=? AND id IN (SELECT value FROM json_each(?))",args.id,JSON.stringify([...new Set(messages.items.map(m=>m.runId).filter(Boolean))])).map(row=>{const r=parse(row);return {runId:r.runId,chatId:r.chatId,status:r.status,timing:r.timing,answerMessageIndex:r.answerMessageIndex,artifacts:r.artifacts,deliverySummary:r.deliverySummary};})};},
  newChat:args=>transaction(()=>{saveChat(args);setMeta('activeChat',args.id);return args.id;}),
  compactChat:args=>transaction(()=>{
    const row=get('SELECT body FROM conversations WHERE id=?',args.id),value=parse(row);
    if(!value)throw new Error('对话不存在');
    const count=get('SELECT count(*) AS n FROM messages WHERE chat_id=?',args.id).n;
    if(!Number.isInteger(args.compact?.upto)||args.compact.upto<1||args.compact.upto>count||typeof args.compact.summary!=='string'||!args.compact.summary.trim()||!Number.isFinite(args.context?.tokens)||args.context.tokens<0||!Number.isFinite(args.context?.limit))throw new Error('压缩结果无效');
    Object.assign(value,{compact:args.compact,context:args.context});
    run('UPDATE conversations SET body=? WHERE id=?',JSON.stringify(value),args.id);return true;
  }),
  removeChats:args=>transaction(()=>removeConversations(args)),
  start:args=>transaction(()=>{const value=chat(args.chatId);if(!value)throw new Error('对话不存在');value.modelId=args.modelId;value.updated=Date.now();if(args.sourceUrl&&!value.sourceUrl){value.sourceUrl=args.sourceUrl;value.sourceTitle=args.sourceTitle??'';value.sourceOrigin=args.sourceOrigin??'';}if(!value.messages.length)value.title=args.text.trim().slice(0,30)||'图片对话';value.messages.push({role:'user',runId:args.run.runId,content:args.text,...(args.attachments?.length?{attachments:args.attachments}:{})});saveChat(value);saveRun(args.run);setMeta('selectedModel',args.modelId);return value;}),
  checkpoint:args=>transaction(()=>{const previous=parse(get('SELECT body FROM runs WHERE id=?',args.runId));if(!previous||previous.chatId!==args.chat.id)throw new Error('任务已失效');if(previous.checkpoint===args.sequence)return;if(previous.checkpoint+1!==args.sequence)throw new Error('检查点乱序');saveChat(args.chat);saveRun({...args.run,checkpoint:args.sequence});}),
  stream:args=>transaction(()=>{const row=get('SELECT body FROM messages WHERE chat_id=? AND position=?',args.chatId,args.messageIndex),value=parse(row);if(value&&value.role!=='assistant')throw new Error('无效流式消息位置');if(!row){const count=get('SELECT count(*) AS n FROM messages WHERE chat_id=?',args.chatId).n;if(args.messageIndex!==count)throw new Error('无效流式消息位置');}run('INSERT INTO messages VALUES (?,?,?,?) ON CONFLICT(chat_id,position) DO UPDATE SET body=excluded.body',randomUUID(),args.chatId,args.messageIndex,JSON.stringify({...value,role:'assistant',runId:args.runId,content:args.content,...(Number.isFinite(args.reasoningElapsedMs)?{reasoningElapsedMs:args.reasoningElapsedMs}:{}),...(typeof args.reasoning==='string'?{reasoning:args.reasoning}:{}),...(args.reasoningStatus?{reasoningStatus:args.reasoningStatus}:{})}));}),
  close(){db.exec('PRAGMA wal_checkpoint(TRUNCATE)');db.close();return true;},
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
  }
};
parentPort!.on('message',({id,method,args})=>{try{const fn=methods[method];if(!fn)throw new Error('未知存储操作');const result=fn(args??{});parentPort!.postMessage({id,result});if(method==='close')parentPort!.close();}catch(error:any){parentPort!.postMessage({id,error:error.message});}});
db.exec('PRAGMA foreign_keys=ON; PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000;');
