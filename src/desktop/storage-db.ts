import type {DatabaseSync} from 'node:sqlite';

export interface StorageDbContext {
  db:DatabaseSync;
  parse:(row:any)=>any;
  get:(sql:string,...args:any[])=>any;
  all:(sql:string,...args:any[])=>any[];
  run:(sql:string,...args:any[])=>any;
  transaction:<T>(fn:()=>T)=>T;
  meta:(key:string,fallback?:any)=>any;
  setMeta:(key:string,value:any)=>void;
  check:(full?:boolean)=>void;
  profileIdOf:(args:any)=>string;
  validHttpUrl:(value:unknown)=>string;
  defaultFolderId:(profileId:string)=>string;
  otherFolderId:(profileId:string)=>string;
  defaultFoldersFor:(profileId:string)=>void;
}

export function createStorageDb(db:DatabaseSync):StorageDbContext{
  const parse=(row:any)=>row?JSON.parse(row.body):null;
  const get=(sql:string,...args:any[])=>db.prepare(sql).get(...args) as any;
  const all=(sql:string,...args:any[])=>db.prepare(sql).all(...args) as any[];
  const run=(sql:string,...args:any[])=>db.prepare(sql).run(...args);

  function transaction<T>(fn:()=>T):T{
    db.exec('BEGIN IMMEDIATE');
    try{const result=fn();db.exec('COMMIT');return result;}
    catch(error){try{db.exec('ROLLBACK');}catch{}throw error;}
  }

  function meta(key:string,fallback:any=null){return parse(get('SELECT body FROM metadata WHERE key=?',key))??fallback;}
  function setMeta(key:string,value:any){run('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET body=excluded.body',key,JSON.stringify(value));}

  function check(full=false){
    const result=get(full?'PRAGMA integrity_check':'PRAGMA quick_check');
    if(Object.values(result)[0]!=='ok'||all('PRAGMA foreign_key_check').length)throw new Error('数据库完整性校验失败');
  }

  function profileIdOf(args:any){return typeof args?.profileId==='string'?args.profileId.trim():'';}
  function defaultFolderId(profileId:string){return profileId?`${profileId}:bar`:'bar';}
  function otherFolderId(profileId:string){return profileId?`${profileId}:other`:'other';}

  function defaultFoldersFor(profileId:string){
    const now=Date.now();
    const barId=defaultFolderId(profileId);
    const otherId=otherFolderId(profileId);
    run('INSERT OR IGNORE INTO bookmark_folders(id,profile_id,name,parent_id,created_at,updated_at) VALUES (?,?,?,?,?,?),(?,?,?,?,?,?)',barId,profileId,'书签栏','',0,now,otherId,profileId,'其他书签','',1,now);
  }

  function validHttpUrl(value:unknown){
    if(typeof value!=='string'||!value.trim())throw new Error('无效网址');
    let parsed:URL;
    try{parsed=new URL(value.trim());}catch{throw new Error('无效网址');}
    if(parsed.protocol!=='http:'&&parsed.protocol!=='https:')throw new Error('仅支持 HTTP(S) 网址');
    return parsed.toString();
  }

  return {
    db,parse,get,all,run,transaction,meta,setMeta,check,
    profileIdOf,validHttpUrl,defaultFolderId,otherFolderId,defaultFoldersFor,
  };
}
