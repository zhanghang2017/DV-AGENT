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
function tabs(){return {urls:all('SELECT url FROM browser_tabs ORDER BY position').map(row=>row.url),active:meta('activeTab',0)};}
function tabItems(){return {items:all('SELECT url,chat_id AS chatId,side_open AS sideOpen FROM browser_tabs ORDER BY position').map((row:any)=>({url:row.url,chatId:row.chatId||'',sideOpen:!!row.sideOpen})),active:meta('activeTab',0)};}
function saveTabs(value:any){
  db.exec('DELETE FROM browser_tabs');
  const items=Array.isArray(value.items)?value.items:(value.urls??[]).map((url:string)=>({url,chatId:'',sideOpen:false}));
  items.forEach((item:any,i:number)=>run('INSERT INTO browser_tabs(position,url,chat_id,side_open) VALUES (?,?,?,?)',i,String(item.url??''),String(item.chatId??''),item.sideOpen?1:0));
  setMeta('activeTab',value.active??0);
}
function exportData(){const data=config();data.chats=all('SELECT id FROM conversations ORDER BY rowid').map(row=>chat(row.id));data.runs=all('SELECT body FROM runs ORDER BY rowid').map(parse);return data;}
function canonical(value:any):any{return Array.isArray(value)?value.map(canonical):value&&typeof value==='object'?Object.fromEntries(Object.keys(value).sort().map(key=>[key,canonical(value[key])])):value;}
const digest=(value:any)=>createHash('sha256').update(JSON.stringify(canonical(value))).digest('hex');
function check(full=false){const result=get(full?'PRAGMA integrity_check':'PRAGMA quick_check');if(Object.values(result)[0]!=='ok'||all('PRAGMA foreign_key_check').length)throw new Error('数据库完整性校验失败');}
function recover(args?:{runId?:string}){transaction(()=>{
  const data=emptyData();
  if(typeof args?.runId==='string'&&args.runId){
    const target=parse(get("SELECT body FROM runs WHERE id=? AND status IN ('pending','running','waiting_permission')",args.runId));
    if(!target)return;
    data.runs=[target];
    const targetChat=target.chatId?chat(target.chatId):null;
    if(targetChat)data.chats=[targetChat];
  }else{
    data.runs=all("SELECT body FROM runs WHERE status IN ('pending','running','waiting_permission')").map(parse);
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

const methods:Record<string,(args:any)=>any>={
  open(){const version=get('PRAGMA user_version').user_version;if(version>5)throw new Error('数据库版本高于当前程序支持版本');
    if(version===5)transaction(()=>{db.exec('PRAGMA user_version=4;');});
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
    const credentialStorageVersion=meta('credentialStorageVersion',0);
    if(![0,1,2].includes(credentialStorageVersion))throw new Error('凭据存储版本高于当前程序支持版本');
    check();return {initialized:meta('initialized',false),credentialStorageVersion};
  },
  initialize(args){return transaction(()=>{if(meta('initialized',false))throw new Error('数据库已经初始化');saveConfig(args.data);args.data.chats.forEach(saveChat);args.data.runs.forEach(saveRun);saveTabs(args.tabs);if(digest(exportData())!==digest(args.data)||digest(tabs())!==digest(args.tabs))throw new Error('迁移内容校验失败');check(true);setMeta('activeChat',get('SELECT id FROM conversations ORDER BY updated DESC,id DESC LIMIT 1')?.id??'');setMeta('pendingCleanup',args.cleanup);setMeta('credentialStorageVersion',2);setMeta('initialized',true);});},
  migrateCredentials(args){return transaction(()=>{if(![0,1].includes(meta('credentialStorageVersion',0)))throw new Error('凭据已迁移');saveConfig(args);setMeta('credentialStorageVersion',2);});},
  cleanup:()=>meta('pendingCleanup',[]),cleanupDone:()=>transaction(()=>setMeta('pendingCleanup',[])),
  config:()=>config(),saveConfig:args=>transaction(()=>saveConfig(args)),
  recover:(args)=>recover(args),tabs:()=>tabs(),tabItems:()=>tabItems(),saveTabs:args=>transaction(()=>saveTabs(args)),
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
  previousTaskState:args=>{if(typeof args.chatId!=='string'||!args.chatId)return null;const value=parse(get("SELECT body FROM runs WHERE chat_id=? AND json_type(body,'$.taskState')='object' AND (json_extract(body,'$.taskState.goal')<>'' OR json_extract(body,'$.taskState.currentStep')<>'' OR json_array_length(body,'$.taskState.completed')>0 OR json_array_length(body,'$.taskState.pending')>0 OR json_array_length(body,'$.taskState.blockers')>0) ORDER BY created DESC,rowid DESC LIMIT 1",args.chatId));return value?{runId:value.runId,updated:value.updated,state:value.taskState}:null;},
  chatPage:args=>{if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效对话 ID');const value=parse(get('SELECT body FROM conversations WHERE id=?',args.id));if(!value)return null;const messages=pageRows('messages',args.id,args.messageBefore);return {...value,messages,traces:pageRows('traces',args.id,args.traceBefore),linkedTraces:linkedTraces(args.id,messages.items),turnRuns:all("SELECT body FROM runs WHERE chat_id=? AND id IN (SELECT value FROM json_each(?))",args.id,JSON.stringify([...new Set(messages.items.map(m=>m.runId).filter(Boolean))])).map(row=>{const r=parse(row);return {runId:r.runId,chatId:r.chatId,status:r.status,timing:r.timing,answerMessageIndex:r.answerMessageIndex,artifacts:r.artifacts};})};},
  newChat:args=>transaction(()=>{saveChat(args);setMeta('activeChat',args.id);return args.id;}),
  compactChat:args=>transaction(()=>{
    const row=get('SELECT body FROM conversations WHERE id=?',args.id),value=parse(row);
    if(!value)throw new Error('对话不存在');
    const count=get('SELECT count(*) AS n FROM messages WHERE chat_id=?',args.id).n;
    if(!Number.isInteger(args.compact?.upto)||args.compact.upto<1||args.compact.upto>count||typeof args.compact.summary!=='string'||!args.compact.summary.trim()||!Number.isFinite(args.context?.tokens)||args.context.tokens<0||!Number.isFinite(args.context?.limit))throw new Error('压缩结果无效');
    Object.assign(value,{compact:args.compact,context:args.context});
    run('UPDATE conversations SET body=? WHERE id=?',JSON.stringify(value),args.id);return true;
  }),
  removeChat:args=>transaction(()=>{if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效对话 ID');run('DELETE FROM runs WHERE chat_id=?',args.id);run('DELETE FROM conversations WHERE id=?',args.id);if(meta('activeChat','')===args.id)setMeta('activeChat',get('SELECT id FROM conversations ORDER BY updated DESC,id DESC LIMIT 1')?.id??'');}),
  removeChats:args=>transaction(()=>{
    if(args.all===true){const deleted=all('SELECT id FROM conversations').map((r:any)=>r.id);run('DELETE FROM runs');run('DELETE FROM conversations');setMeta('activeChat','');return deleted;}
    const ids=Array.isArray(args.ids)?[...new Set(args.ids)]:[];
    if(!ids.length||ids.length>500||ids.some((id:any)=>typeof id!=='string'||!id||id.length>100))throw new Error('无效对话 ID 列表');
    for(const id of ids){run('DELETE FROM runs WHERE chat_id=?',id);run('DELETE FROM conversations WHERE id=?',id);}
    if(ids.includes(meta('activeChat','')))setMeta('activeChat',get('SELECT id FROM conversations ORDER BY updated DESC,id DESC LIMIT 1')?.id??'');
    return ids;
  }),
  start:args=>transaction(()=>{const value=chat(args.chatId);if(!value)throw new Error('对话不存在');value.modelId=args.modelId;value.updated=Date.now();if(args.sourceUrl&&!value.sourceUrl){value.sourceUrl=args.sourceUrl;value.sourceTitle=args.sourceTitle??'';value.sourceOrigin=args.sourceOrigin??'';}if(!value.messages.length)value.title=args.text.trim().slice(0,30)||'图片对话';value.messages.push({role:'user',runId:args.run.runId,content:args.text,...(args.attachments?.length?{attachments:args.attachments}:{})});saveChat(value);saveRun(args.run);setMeta('selectedModel',args.modelId);return value;}),
  checkpoint:args=>transaction(()=>{const previous=parse(get('SELECT body FROM runs WHERE id=?',args.runId));if(!previous||previous.chatId!==args.chat.id)throw new Error('任务已失效');if(previous.checkpoint===args.sequence)return;if(previous.checkpoint+1!==args.sequence)throw new Error('检查点乱序');saveChat(args.chat);saveRun({...args.run,checkpoint:args.sequence});}),
  stream:args=>transaction(()=>{const row=get('SELECT body FROM messages WHERE chat_id=? AND position=?',args.chatId,args.messageIndex),value=parse(row);if(value&&value.role!=='assistant')throw new Error('无效流式消息位置');if(!row){const count=get('SELECT count(*) AS n FROM messages WHERE chat_id=?',args.chatId).n;if(args.messageIndex!==count)throw new Error('无效流式消息位置');}run('INSERT INTO messages VALUES (?,?,?,?) ON CONFLICT(chat_id,position) DO UPDATE SET body=excluded.body',randomUUID(),args.chatId,args.messageIndex,JSON.stringify({...value,role:'assistant',runId:args.runId,content:args.content,...(Number.isFinite(args.reasoningElapsedMs)?{reasoningElapsedMs:args.reasoningElapsedMs}:{}),...(typeof args.reasoning==='string'?{reasoning:args.reasoning}:{}),...(args.reasoningStatus?{reasoningStatus:args.reasoningStatus}:{})}));}),
  close(){db.exec('PRAGMA wal_checkpoint(TRUNCATE)');db.close();return true;},
  historyRecord:args=>transaction(()=>{
    const url=validHttpUrl(args.url),title=typeof args.title==='string'&&args.title.trim()?args.title.trim().slice(0,300):url,now=Date.now();
    run(`INSERT INTO browser_history(id,url,title,visited_at,visit_count) VALUES (?,?,?,?,1)
      ON CONFLICT(url) DO UPDATE SET title=CASE WHEN excluded.title<>excluded.url THEN excluded.title ELSE browser_history.title END,visited_at=excluded.visited_at,visit_count=browser_history.visit_count+1`,randomUUID(),url,title,now);
    return true;
  }),
  historyList:args=>{
    const query=typeof args.query==='string'?args.query.trim():'';
    if(query.length>1000)throw new Error('无效搜索词');
    const limit=Math.min(200,Math.max(1,Number(args.limit)||100));
    const items=query
      ?all('SELECT id,url,title,visited_at AS visitedAt,visit_count AS visitCount FROM browser_history WHERE instr(lower(title),lower(?))>0 OR instr(lower(url),lower(?))>0 ORDER BY visited_at DESC LIMIT ?',query,query,limit)
      :all('SELECT id,url,title,visited_at AS visitedAt,visit_count AS visitCount FROM browser_history ORDER BY visited_at DESC LIMIT ?',limit);
    return {items};
  },
  historyRemove:args=>transaction(()=>{if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效历史 ID');run('DELETE FROM browser_history WHERE id=?',args.id);return true;}),
  historyClear:()=>transaction(()=>{run('DELETE FROM browser_history');return true;}),
  bookmarkList:args=>{
    const query=typeof args.query==='string'?args.query.trim():'';
    if(query.length>1000)throw new Error('无效搜索词');
    const folderId=typeof args.folderId==='string'?args.folderId.trim():'';
    const folders=all('SELECT id,name,parent_id AS parentId,created_at AS createdAt FROM bookmark_folders ORDER BY created_at ASC,name ASC');
    let items;
    if(query)items=all('SELECT id,url,title,folder_id AS folderId,created_at AS createdAt FROM bookmarks WHERE instr(lower(title),lower(?))>0 OR instr(lower(url),lower(?))>0 ORDER BY created_at DESC',query,query);
    else if(folderId)items=all('SELECT id,url,title,folder_id AS folderId,created_at AS createdAt FROM bookmarks WHERE folder_id=? ORDER BY created_at DESC',folderId);
    else items=all('SELECT id,url,title,folder_id AS folderId,created_at AS createdAt FROM bookmarks ORDER BY created_at DESC');
    return {folders,items};
  },
  bookmarkToggle:args=>transaction(()=>{
    const url=validHttpUrl(args.url);
    const existing=get('SELECT id FROM bookmarks WHERE url=?',url);
    if(existing){run('DELETE FROM bookmarks WHERE id=?',existing.id);return {bookmarked:false};}
    const title=typeof args.title==='string'&&args.title.trim()?args.title.trim().slice(0,300):url;
    const folderId=typeof args.folderId==='string'&&get('SELECT id FROM bookmark_folders WHERE id=?',args.folderId)?args.folderId:'bar';
    run('INSERT INTO bookmarks(id,url,title,created_at,folder_id) VALUES (?,?,?,?,?)',randomUUID(),url,title,Date.now(),folderId);
    return {bookmarked:true,title,folderId};
  }),
  bookmarkSave:args=>transaction(()=>{
    const url=validHttpUrl(args.url);
    const title=typeof args.title==='string'&&args.title.trim()?args.title.trim().slice(0,300):url;
    const folderId=typeof args.folderId==='string'&&get('SELECT id FROM bookmark_folders WHERE id=?',args.folderId)?args.folderId:undefined;
    if(folderId)run('INSERT INTO bookmarks(id,url,title,created_at,folder_id) VALUES (?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET title=excluded.title,folder_id=excluded.folder_id',randomUUID(),url,title,Date.now(),folderId);
    else run('INSERT INTO bookmarks(id,url,title,created_at,folder_id) VALUES (?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET title=excluded.title',randomUUID(),url,title,Date.now(),'bar');
    return {bookmarked:true,title,folderId:folderId??get('SELECT folder_id AS folderId FROM bookmarks WHERE url=?',url)?.folderId??'bar'};
  }),
  bookmarkGet:args=>{
    const url=validHttpUrl(args.url);
    return get('SELECT id,url,title,folder_id AS folderId FROM bookmarks WHERE url=?',url)??null;
  },
  bookmarkMove:args=>transaction(()=>{
    if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效书签 ID');
    if(typeof args.folderId!=='string'||!get('SELECT id FROM bookmark_folders WHERE id=?',args.folderId))throw new Error('目标文件夹不存在');
    run('UPDATE bookmarks SET folder_id=? WHERE id=?',args.folderId,args.id);return true;
  }),
  bookmarkFolderCreate:args=>transaction(()=>{
    const name=typeof args.name==='string'?args.name.trim().slice(0,120):'';
    if(!name)throw new Error('请输入文件夹名称');
    const parentId=typeof args.parentId==='string'&&get('SELECT id FROM bookmark_folders WHERE id=?',args.parentId)?args.parentId:'bar';
    const id=randomUUID();
    run('INSERT INTO bookmark_folders(id,name,parent_id,created_at) VALUES (?,?,?,?)',id,name,parentId,Date.now());
    return {id,name,parentId};
  }),
  bookmarkFolderRename:args=>transaction(()=>{
    if(typeof args.id!=='string'||!args.id||args.id==='bar'||args.id==='other')throw new Error('默认文件夹不能重命名');
    const name=typeof args.name==='string'?args.name.trim().slice(0,120):'';
    if(!name)throw new Error('请输入文件夹名称');
    run('UPDATE bookmark_folders SET name=? WHERE id=?',name,args.id);return true;
  }),
  bookmarkFolderRemove:args=>transaction(()=>{
    if(typeof args.id!=='string'||!args.id||args.id==='bar'||args.id==='other')throw new Error('默认文件夹不能删除');
    const queue=[args.id],visited=new Set<string>(),toDelete:string[]=[];
    while(queue.length){
      const cur=queue.shift()!;
      if(visited.has(cur))continue;
      visited.add(cur);toDelete.push(cur);
      for(const child of all('SELECT id FROM bookmark_folders WHERE parent_id=?',cur))if(!visited.has(child.id))queue.push(child.id);
    }
    for(const fid of toDelete){run('DELETE FROM bookmarks WHERE folder_id=?',fid);run('DELETE FROM bookmark_folders WHERE id=?',fid);}
    return true;
  }),
  bookmarkRemove:args=>transaction(()=>{if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效书签 ID');run('DELETE FROM bookmarks WHERE id=?',args.id);return true;}),
  omniboxSuggest:args=>{
    const q=typeof args.query==='string'?args.query.trim():'';
    if(q.length>1000)throw new Error('无效搜索词');
    if(!q)return {bookmarks:all('SELECT url,title FROM bookmarks ORDER BY created_at DESC LIMIT 5'),history:all('SELECT url,title FROM browser_history ORDER BY visited_at DESC LIMIT 8')};
    return {
      bookmarks:all('SELECT url,title FROM bookmarks WHERE instr(lower(title),lower(?))>0 OR instr(lower(url),lower(?))>0 ORDER BY created_at DESC LIMIT 5',q,q),
      history:all('SELECT url,title FROM browser_history WHERE instr(lower(title),lower(?))>0 OR instr(lower(url),lower(?))>0 ORDER BY visit_count DESC,visited_at DESC LIMIT 8',q,q)
    };
  }
};
parentPort!.on('message',({id,method,args})=>{try{const fn=methods[method];if(!fn)throw new Error('未知存储操作');const result=fn(args??{});parentPort!.postMessage({id,result});if(method==='close')parentPort!.close();}catch(error:any){parentPort!.postMessage({id,error:error.message});}});
db.exec('PRAGMA foreign_keys=ON; PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA busy_timeout=5000;');
