import {randomUUID} from 'node:crypto';
import type {DatabaseSync} from 'node:sqlite';
import type {StorageDbContext} from './storage-db.js';

export function ensureResourceTables(db:DatabaseSync):void{
  db.exec(`
    CREATE TABLE IF NOT EXISTS resources(
      id TEXT PRIMARY KEY,
      profile_id TEXT NOT NULL DEFAULT '',
      chat_id TEXT NOT NULL,
      run_id TEXT NOT NULL DEFAULT '',
      parent_run_id TEXT NOT NULL DEFAULT '',
      provider TEXT NOT NULL,
      source_key TEXT NOT NULL DEFAULT '',
      name TEXT NOT NULL,
      mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
      capabilities TEXT NOT NULL DEFAULT '[]',
      status TEXT NOT NULL DEFAULT 'ready',
      trust_level TEXT NOT NULL DEFAULT 'unverified_external',
      host_saved INTEGER NOT NULL DEFAULT 1,
      content_verified INTEGER NOT NULL DEFAULT 0,
      origin_json TEXT NOT NULL DEFAULT '{}',
      latest_version INTEGER NOT NULL DEFAULT 0,
      created_at INTEGER NOT NULL,
      updated_at INTEGER NOT NULL,
      deleted_at INTEGER
    );
    CREATE INDEX IF NOT EXISTS resources_scope ON resources(profile_id,chat_id,updated_at DESC);
    CREATE UNIQUE INDEX IF NOT EXISTS resources_source_key
      ON resources(profile_id,chat_id,provider,source_key)
      WHERE source_key<>'' AND deleted_at IS NULL;

    CREATE TABLE IF NOT EXISTS resource_versions(
      resource_id TEXT NOT NULL REFERENCES resources(id) ON DELETE CASCADE,
      version INTEGER NOT NULL,
      call_id TEXT NOT NULL DEFAULT '',
      output_index INTEGER NOT NULL DEFAULT 0,
      mime_type TEXT NOT NULL,
      size_bytes INTEGER NOT NULL,
      char_count INTEGER,
      digest TEXT NOT NULL,
      storage_kind TEXT NOT NULL,
      storage_ref TEXT NOT NULL DEFAULT '',
      representation TEXT NOT NULL DEFAULT 'original',
      derived_from_resource_id TEXT NOT NULL DEFAULT '',
      derived_from_version INTEGER NOT NULL DEFAULT 0,
      preview TEXT NOT NULL DEFAULT '',
      last_used_at INTEGER NOT NULL DEFAULT 0,
      use_count INTEGER NOT NULL DEFAULT 0,
      created_at INTEGER NOT NULL,
      PRIMARY KEY(resource_id,version)
    );
    CREATE UNIQUE INDEX IF NOT EXISTS resource_versions_call
      ON resource_versions(call_id,output_index)
      WHERE call_id<>'';

    CREATE TABLE IF NOT EXISTS resource_refs(
      id TEXT PRIMARY KEY,
      resource_id TEXT NOT NULL REFERENCES resources(id) ON DELETE CASCADE,
      version INTEGER NOT NULL,
      holder_kind TEXT NOT NULL,
      holder_id TEXT NOT NULL,
      chat_id TEXT NOT NULL,
      run_id TEXT NOT NULL DEFAULT '',
      created_at INTEGER NOT NULL,
      UNIQUE(resource_id,version,holder_kind,holder_id)
    );
    CREATE INDEX IF NOT EXISTS resource_refs_run ON resource_refs(run_id) WHERE run_id<>'';
    CREATE INDEX IF NOT EXISTS resource_refs_chat ON resource_refs(chat_id);
    CREATE INDEX IF NOT EXISTS resource_refs_holder ON resource_refs(holder_kind,holder_id);

    CREATE TABLE IF NOT EXISTS compact_checkpoints(
      id TEXT PRIMARY KEY,
      chat_id TEXT NOT NULL,
      run_id TEXT NOT NULL DEFAULT '',
      version INTEGER NOT NULL,
      history_revision INTEGER NOT NULL DEFAULT 0,
      range_digest TEXT NOT NULL DEFAULT '',
      upto INTEGER NOT NULL DEFAULT 0,
      summary_json TEXT NOT NULL DEFAULT '[]',
      evicted_json TEXT NOT NULL DEFAULT '[]',
      budget_json TEXT NOT NULL DEFAULT '{}',
      projection_fingerprint TEXT NOT NULL DEFAULT '',
      created_at INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS compact_checkpoints_chat ON compact_checkpoints(chat_id,version DESC);
  `);
  const cols=db.prepare('PRAGMA table_info(resource_versions)').all() as Array<{name:string}>;
  const colNames=new Set(cols.map(c=>c.name));
  if(!colNames.has('last_used_at')){
    db.exec('ALTER TABLE resource_versions ADD COLUMN last_used_at INTEGER NOT NULL DEFAULT 0');
  }
  if(!colNames.has('use_count')){
    db.exec('ALTER TABLE resource_versions ADD COLUMN use_count INTEGER NOT NULL DEFAULT 0');
  }
}

function mapRow(r:any,v:any){
  if(!r)return null;
  return {
    resourceId:r.id,
    version:v?.version??r.latest_version??0,
    profileId:r.profile_id,
    chatId:r.chat_id,
    runId:r.run_id,
    parentRunId:r.parent_run_id,
    provider:r.provider,
    sourceKey:r.source_key,
    name:r.name,
    mimeType:v?.mime_type??r.mime_type,
    capabilities:JSON.parse(r.capabilities||'[]'),
    status:r.deleted_at?'deleted':r.status,
    trustLevel:r.trust_level,
    hostSaved:!!r.host_saved,
    contentVerified:!!r.content_verified,
    origin:JSON.parse(r.origin_json||'{}'),
    latestVersion:r.latest_version,
    sizeBytes:v?.size_bytes??0,
    charCount:v?.char_count??null,
    digest:v?.digest??'',
    storageKind:v?.storage_kind??'',
    storageRef:v?.storage_ref??'',
    representation:v?.representation??'original',
    derivedFromResourceId:v?.derived_from_resource_id??'',
    derivedFromVersion:v?.derived_from_version??0,
    preview:v?.preview??'',
    lastUsedAt:v?.last_used_at??0,
    useCount:v?.use_count??0,
    createdAt:v?.created_at??r.created_at,
    updatedAt:r.updated_at,
  };
}

export function commitCompactCheckpoint(ctx:StorageDbContext,args:any){
  const {get,all,run}=ctx;
  const now=Date.now();
  const chatId=String(args?.chatId??'');
  if(!chatId)throw new Error('缺少对话 ID');
  const latest=get('SELECT * FROM compact_checkpoints WHERE chat_id=? ORDER BY version DESC,created_at DESC LIMIT 1',chatId);
  const nextVersion=(latest?.version??0)+1;
  const newId=String(args?.id||randomUUID());
  const historyRevision=Number(args?.historyRevision??0);
  const rangeDigest=String(args?.rangeDigest??'');
  if(args?.expectedHistoryRevision!==undefined&&args.expectedHistoryRevision!==historyRevision){
    throw new Error('历史修订号不匹配，拒绝提交过期检查点');
  }
  if(args?.expectedRangeDigest&&args.expectedRangeDigest!==rangeDigest){
    throw new Error('历史内容指纹不匹配，拒绝提交过期检查点');
  }
  run(
    `INSERT INTO compact_checkpoints(id,chat_id,run_id,version,history_revision,range_digest,upto,summary_json,evicted_json,budget_json,projection_fingerprint,created_at)
     VALUES (?,?,?,?,?,?,?,?,?,?,?,?)`,
    newId,
    chatId,
    String(args?.runId??''),
    nextVersion,
    historyRevision,
    rangeDigest,
    Number(args?.upto??0),
    JSON.stringify(Array.isArray(args?.summarySegments)?args.summarySegments:[]),
    JSON.stringify(Array.isArray(args?.evicted)?args.evicted:[]),
    JSON.stringify(args?.budget&&typeof args.budget==='object'?args.budget:{}),
    String(args?.projectionFingerprint??''),
    now,
  );
  // Cumulative handoff: merge still-valid old checkpoint refs + newly archived refs, insert new BEFORE deleting old.
  const cumulative=new Map<string,{resourceId:string;version:number}>();
  if(latest?.id){
    const prevRefs=all(
      "SELECT resource_id AS resourceId,version FROM resource_refs WHERE chat_id=? AND holder_kind='checkpoint' AND holder_id=?",
      chatId,latest.id,
    );
    for(const r of prevRefs){
      cumulative.set(`${r.resourceId}:${r.version}`,{resourceId:r.resourceId,version:r.version});
    }
  }
  for(const r of (Array.isArray(args?.cumulativeRefs)?args.cumulativeRefs:[])){
    if(r?.resourceId&&Number.isInteger(r.version)&&r.version>0){
      cumulative.set(`${r.resourceId}:${r.version}`,{resourceId:String(r.resourceId),version:Number(r.version)});
    }
  }
  for(const ref of cumulative.values()){
    run(
      `INSERT OR IGNORE INTO resource_refs(id,resource_id,version,holder_kind,holder_id,chat_id,run_id,created_at)
       VALUES (?,?,?,?,?,?,?,?)`,
      randomUUID(),ref.resourceId,ref.version,'checkpoint',newId,chatId,String(args?.runId??''),now,
    );
  }
  run(
    "DELETE FROM resource_refs WHERE chat_id=? AND holder_kind='checkpoint' AND holder_id<>?",
    chatId,newId,
  );
  return {id:newId,version:nextVersion};
}

export function createResourceMethods(ctx:StorageDbContext):Record<string,(args?:any)=>any>{
  const {get,all,run,transaction}=ctx;

  function fetchVersion(resourceId:string,version?:number){
    const r=get('SELECT * FROM resources WHERE id=?',resourceId);
    if(!r)return null;
    const ver=Number.isInteger(version)&&version!>0?version:r.latest_version;
    const v=ver>0?get('SELECT * FROM resource_versions WHERE resource_id=? AND version=?',resourceId,ver):null;
    if(Number.isInteger(version)&&version!>0&&!v)return null;
    return mapRow(r,v);
  }

  return {
    resourceByCall:args=>{
      const callId=String(args?.callId||'').trim();
      const outputIndex=Number.isInteger(args?.outputIndex)?args.outputIndex:0;
      if(!callId)return null;
      const v=get('SELECT * FROM resource_versions WHERE call_id=? AND output_index=?',callId,outputIndex);
      if(!v)return null;
      const r=get('SELECT * FROM resources WHERE id=?',v.resource_id);
      return mapRow(r,v);
    },
    resourceBySource:args=>{
      const profileId=String(args?.profileId??'');
      const chatId=String(args?.chatId??'');
      const provider=String(args?.provider??'');
      const sourceKey=String(args?.sourceKey??'');
      if(!chatId||!provider||!sourceKey)return null;
      const r=get('SELECT * FROM resources WHERE profile_id=? AND chat_id=? AND provider=? AND source_key=? AND deleted_at IS NULL',profileId,chatId,provider,sourceKey);
      if(!r)return null;
      return fetchVersion(r.id);
    },
    resourceGet:args=>{
      const id=String(args?.resourceId||'');
      if(!id)return null;
      return fetchVersion(id,args?.version);
    },
    resourceRegister:args=>transaction(()=>{
      const now=Date.now();
      const callId=String(args?.callId||'').trim();
      const outputIndex=Number.isInteger(args?.outputIndex)?args.outputIndex:0;
      const profileId=String(args?.profileId??'');
      const chatId=String(args?.chatId??'');
      const incomingDigest=String(args?.digest??'');
      if(callId){
        const existingV=get('SELECT * FROM resource_versions WHERE call_id=? AND output_index=?',callId,outputIndex);
        if(existingV){
          const existingR=get('SELECT * FROM resources WHERE id=?',existingV.resource_id);
          if(!existingR||existingR.profile_id!==profileId||existingR.chat_id!==chatId){
            throw new Error('幂等键归属与当前身份或会话不匹配');
          }
          if(incomingDigest&&existingV.digest&&existingV.digest!==incomingDigest){
            throw new Error('同一工具调用幂等键对应不同内容，拒绝复用');
          }
          return mapRow(existingR,existingV);
        }
      }
      const runId=String(args?.runId??'');
      const parentRunId=String(args?.parentRunId??'');
      const provider=String(args?.provider??'tool_result');
      const sourceKey=String(args?.sourceKey??'');
      const name=String(args?.name??'resource');
      const mimeType=String(args?.mimeType??'application/octet-stream');
      const capabilities=JSON.stringify(Array.isArray(args?.capabilities)?args.capabilities:[]);
      const status=String(args?.status??'ready');
      const trustLevel=String(args?.trustLevel??'unverified_external');
      const hostSaved=args?.hostSaved===false?0:1;
      const contentVerified=args?.contentVerified===true?1:0;
      const originJson=JSON.stringify(args?.origin&&typeof args.origin==='object'?args.origin:{});

      let resource=sourceKey
        ?get('SELECT * FROM resources WHERE profile_id=? AND chat_id=? AND provider=? AND source_key=? AND deleted_at IS NULL',profileId,chatId,provider,sourceKey)
        :(args?.resourceId?get('SELECT * FROM resources WHERE id=? AND deleted_at IS NULL',args.resourceId):null);

      let resourceId:string;
      let nextVersion:number;
      if(resource){
        resourceId=resource.id;
        nextVersion=(resource.latest_version??0)+(args?.hasContent===false?0:1);
        run(
          'UPDATE resources SET name=?,mime_type=?,capabilities=?,status=?,trust_level=?,host_saved=?,content_verified=?,origin_json=?,latest_version=?,updated_at=? WHERE id=?',
          name,mimeType,capabilities,status,trustLevel,hostSaved,contentVerified,originJson,nextVersion,now,resourceId,
        );
      }else{
        resourceId=typeof args?.resourceId==='string'&&args.resourceId?args.resourceId:randomUUID();
        nextVersion=args?.hasContent===false?0:1;
        run(
          `INSERT INTO resources(id,profile_id,chat_id,run_id,parent_run_id,provider,source_key,name,mime_type,capabilities,status,trust_level,host_saved,content_verified,origin_json,latest_version,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
          resourceId,profileId,chatId,runId,parentRunId,provider,sourceKey,name,mimeType,capabilities,status,trustLevel,hostSaved,contentVerified,originJson,nextVersion,now,now,
        );
      }

      if(nextVersion>0&&args?.hasContent!==false){
        run(
          `INSERT INTO resource_versions(resource_id,version,call_id,output_index,mime_type,size_bytes,char_count,digest,storage_kind,storage_ref,representation,derived_from_resource_id,derived_from_version,preview,last_used_at,use_count,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
          resourceId,
          nextVersion,
          callId,
          outputIndex,
          mimeType,
          Number(args?.sizeBytes??0),
          args?.charCount??null,
          String(args?.digest??''),
          String(args?.storageKind??provider),
          String(args?.storageRef??''),
          String(args?.representation??'original'),
          String(args?.derivedFromResourceId??''),
          Number(args?.derivedFromVersion??0),
          String(args?.preview??''),
          now,
          1,
          now,
        );
        if(args?.holderKind&&args?.holderId){
          run(
            `INSERT OR IGNORE INTO resource_refs(id,resource_id,version,holder_kind,holder_id,chat_id,run_id,created_at)
             VALUES (?,?,?,?,?,?,?,?)`,
            randomUUID(),resourceId,nextVersion,String(args.holderKind),String(args.holderId),chatId,runId,now,
          );
        }
      }
      return fetchVersion(resourceId,nextVersion>0?nextVersion:undefined);
    }),
    resourceList:args=>{
      const profileId=String(args?.profileId??'');
      const chatId=String(args?.chatId??'');
      const rows=all(
        'SELECT * FROM resources WHERE profile_id=? AND chat_id=? AND deleted_at IS NULL ORDER BY updated_at DESC',
        profileId,chatId,
      );
      return rows.map((r:any)=>{
        const v=r.latest_version>0?get('SELECT * FROM resource_versions WHERE resource_id=? AND version=?',r.id,r.latest_version):null;
        return mapRow(r,v);
      });
    },
    resourcePin:args=>transaction(()=>{
      const now=Date.now();
      run(
        `INSERT OR IGNORE INTO resource_refs(id,resource_id,version,holder_kind,holder_id,chat_id,run_id,created_at)
         VALUES (?,?,?,?,?,?,?,?)`,
        randomUUID(),String(args.resourceId),Number(args.version),String(args.holderKind),String(args.holderId),String(args.chatId),String(args.runId??''),now,
      );
      return true;
    }),
    resourceUpdateStatus:args=>transaction(()=>{
      run('UPDATE resources SET status=?,updated_at=? WHERE id=?',String(args.status),Date.now(),String(args.resourceId));
      return true;
    }),
    compactCheckpointLatest:args=>{
      const chatId=String(args?.chatId??'');
      if(!chatId)return null;
      const row=get('SELECT * FROM compact_checkpoints WHERE chat_id=? ORDER BY version DESC,created_at DESC LIMIT 1',chatId);
      if(!row)return null;
      return {
        id:row.id,
        chatId:row.chat_id,
        runId:row.run_id,
        version:row.version,
        historyRevision:row.history_revision,
        rangeDigest:row.range_digest,
        upto:row.upto,
        summarySegments:JSON.parse(row.summary_json||'[]'),
        evicted:JSON.parse(row.evicted_json||'[]'),
        budget:JSON.parse(row.budget_json||'{}'),
        projectionFingerprint:row.projection_fingerprint,
        createdAt:row.created_at,
      };
    },
    compactCheckpointCommit:args=>transaction(()=>commitCompactCheckpoint(ctx,args)),
    resourceTouch:args=>transaction(()=>{
      const resourceId=String(args?.resourceId??'');
      const version=Number(args?.version??0);
      if(!resourceId||!Number.isInteger(version)||version<=0)return false;
      const now=Date.now();
      run('UPDATE resource_versions SET last_used_at=?,use_count=use_count+1 WHERE resource_id=? AND version=?',now,resourceId,version);
      return true;
    }),
    resourceStaleCompactOps:()=>{
      return all("SELECT DISTINCT holder_id AS operationId FROM resource_refs WHERE holder_kind='compact_temp'").map((r:any)=>String(r.operationId)).filter(Boolean);
    },
    resourceReleaseOperation:args=>transaction(()=>{
      const operationId=String(args?.operationId??'');
      if(!operationId)return {removedBlobs:[],removedToolResults:[]};
      const owned=all(
        "SELECT DISTINCT resource_id AS resourceId,version,chat_id AS chatId FROM resource_refs WHERE holder_kind='compact_temp' AND holder_id=?",
        operationId,
      );
      run("DELETE FROM resource_refs WHERE holder_kind='compact_temp' AND holder_id=?",operationId);
      const removedBlobs:string[]=[];
      const removedToolResults:Array<{chatId:string;ref:string}>=[];
      for(const item of owned){
        const hasRef=get(
          'SELECT 1 FROM resource_refs WHERE resource_id=? AND version=? LIMIT 1',
          item.resourceId,item.version,
        );
        if(hasRef)continue;
        const rv=get(
          'SELECT storage_kind AS storageKind,storage_ref AS storageRef FROM resource_versions WHERE resource_id=? AND version=?',
          item.resourceId,item.version,
        );
        if(!rv)continue;
        if(rv.storageKind==='resource_blob'&&rv.storageRef)removedBlobs.push(rv.storageRef);
        if(rv.storageKind==='tool_result'&&rv.storageRef)removedToolResults.push({chatId:item.chatId,ref:rv.storageRef});
        run('DELETE FROM resource_versions WHERE resource_id=? AND version=?',item.resourceId,item.version);
        run(
          `UPDATE resources SET status='deleted',deleted_at=? WHERE id=? AND deleted_at IS NULL
           AND NOT EXISTS(SELECT 1 FROM resource_versions rv WHERE rv.resource_id=resources.id)`,
          Date.now(),item.resourceId,
        );
      }
      return {removedBlobs,removedToolResults};
    }),
    resourceReleaseRun:args=>transaction(()=>{
      const runId=String(args?.runId??'');
      if(!runId)return {removedBlobs:[]};
      run("DELETE FROM resource_refs WHERE run_id=? AND holder_kind='run_temp'",runId);
      const orphans=all(
        `SELECT rv.resource_id AS resourceId,rv.version,rv.storage_kind AS storageKind,rv.storage_ref AS storageRef
         FROM resource_versions rv
         JOIN resources r ON r.id=rv.resource_id
         WHERE r.run_id=? AND rv.storage_kind='resource_blob'
           AND NOT EXISTS(SELECT 1 FROM resource_refs rr WHERE rr.resource_id=rv.resource_id AND rr.version=rv.version)`,
        runId,
      );
      for(const o of orphans){
        run('DELETE FROM resource_versions WHERE resource_id=? AND version=?',o.resourceId,o.version);
      }
      run(
        `UPDATE resources SET status='deleted',deleted_at=? WHERE run_id=? AND deleted_at IS NULL
         AND NOT EXISTS(SELECT 1 FROM resource_versions rv WHERE rv.resource_id=resources.id)`,
        Date.now(),runId,
      );
      return {removedBlobs:orphans.map((o:any)=>o.storageRef).filter(Boolean)};
    }),
    resourceMarkDeleted:args=>transaction(()=>{
      const id=String(args?.resourceId??'');
      if(!id)return false;
      run("UPDATE resources SET status='deleted',deleted_at=?,updated_at=? WHERE id=?",Date.now(),Date.now(),id);
      return true;
    }),
    resourceRemoveChat:args=>transaction(()=>{
      const chatId=String(args?.chatId??'');
      if(!chatId)return {removedBlobs:[]};
      const blobs=all(
        `SELECT rv.storage_ref AS storageRef FROM resource_versions rv
         JOIN resources r ON r.id=rv.resource_id
         WHERE r.chat_id=? AND rv.storage_kind='resource_blob'`,
        chatId,
      ).map((row:any)=>row.storageRef).filter(Boolean);
      run("UPDATE resources SET status='deleted',deleted_at=? WHERE chat_id=?",Date.now(),chatId);
      run('DELETE FROM resource_refs WHERE chat_id=?',chatId);
      run('DELETE FROM resources WHERE chat_id=?',chatId);
      return {removedBlobs:blobs};
    }),
  };
}
