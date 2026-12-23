import {createHash,randomUUID} from 'node:crypto';
import {mkdir,readdir,readFile,realpath,rename,rm,stat,writeFile} from 'node:fs/promises';
import path from 'node:path';
import type {ArtifactsStore} from './artifacts.js';
import type {ChatImages} from './chat-images.js';
import type {Repository} from './repository.js';
import type {ToolResults} from './tool-results.js';

export type ResourceStatus='pending'|'ready'|'source_unavailable'|'access_revoked'|'deleted';
export type ResourceTrustLevel='user_provided'|'host_generated'|'unverified_external';
export type ResourceCapability='read'|'search'|'preview'|'parse'|'mount'|'submit';
export type ResourceProviderId='workspace'|'tool_result'|'chat_image'|'playwright_output'|'external_mcp';

export interface ResourceRef{
  resourceId:string;
  version:number;
  status?:ResourceStatus;
  name?:string;
  mimeType?:string;
  uri?:string;
  server?:string;
}

export interface ResourceOrigin{
  provider:ResourceProviderId;
  server?:string;
  account?:string;
  uri?:string;
  callId?:string;
  outputIndex?:number;
  derivedFrom?:{resourceId:string;version:number};
  [key:string]:unknown;
}

export interface ResourceDescriptor{
  resourceId:string;
  version:number;
  profileId:string;
  chatId:string;
  runId:string;
  parentRunId?:string;
  provider:ResourceProviderId;
  sourceKey:string;
  name:string;
  mimeType:string;
  capabilities:ResourceCapability[];
  status:ResourceStatus;
  trustLevel:ResourceTrustLevel;
  hostSaved:boolean;
  contentVerified:boolean;
  origin:ResourceOrigin;
  latestVersion:number;
  sizeBytes:number;
  charCount:number|null;
  digest:string;
  storageKind:string;
  storageRef:string;
  representation:string;
  derivedFromResourceId?:string;
  derivedFromVersion?:number;
  preview:string;
  lastUsedAt?:number;
  useCount?:number;
  createdAt:number;
  updatedAt:number;
}

export interface ResourceContext{
  profileId:string;
  chatId:string;
  runId:string;
  parentRunId?:string;
  isAccountAllowed?:(server:string,account:string)=>boolean;
}

export interface ResourceRegisterInput{
  resourceId?:string;
  provider:ResourceProviderId;
  sourceKey?:string;
  name:string;
  mimeType?:string;
  capabilities?:ResourceCapability[];
  status?:ResourceStatus;
  trustLevel?:ResourceTrustLevel;
  hostSaved?:boolean;
  contentVerified?:boolean;
  origin?:Partial<ResourceOrigin>;
  callId?:string;
  outputIndex?:number;
  content?:string|Buffer;
  storageKind?:string;
  storageRef?:string;
  representation?:string;
  derivedFrom?:{resourceId:string;version:number};
  preview?:string;
  holderKind?:'message'|'checkpoint'|'delivery_receipt'|'derived_resource'|'run_temp'|'compact_temp'|'subagent_export';
  holderId?:string;
  sizeBytes?:number;
  charCount?:number;
  digest?:string;
}

export interface ResourceReadOptions{
  offset?:number;
  limit?:number;
  query?:string;
  encoding?:'utf8'|'base64';
  refresh?:boolean;
  purpose?:'agent_read'|'maintenance'|'summary';
}

export interface ResourceReadResult{
  ref:ResourceRef;
  descriptor:ResourceDescriptor;
  text?:string;
  dataBase64?:string;
  mimeType:string;
  totalChars?:number;
  offset?:number;
  limit?:number;
  hasMore?:boolean;
  nextOffset?:number|null;
  matches?:Array<{offset:number;excerpt:string}>;
}

export interface ResourceMaterialized{
  ref:ResourceRef;
  descriptor:ResourceDescriptor;
  path?:string;
  bytes?:Buffer;
}

export interface ResourceProvider{
  readonly id:ResourceProviderId;
  read?(ctx:ResourceContext,descriptor:ResourceDescriptor,options:ResourceReadOptions):Promise<ResourceReadResult>;
  materialize?(ctx:ResourceContext,descriptor:ResourceDescriptor):Promise<ResourceMaterialized>;
  resolvePending?(ctx:ResourceContext,descriptor:ResourceDescriptor):Promise<{content:Buffer|string;mimeType?:string;name?:string}>;
}

const DEFAULT_READ_LIMIT=6000;
const MAX_READ_LIMIT=16000;
const MAX_BLOB_BYTES=20*1024*1024;
const sha256=(buf:Buffer)=>createHash('sha256').update(buf).digest('hex');

function textSliceAndSearch(text:string,options:ResourceReadOptions){
  const rawLimit=options.limit===undefined?DEFAULT_READ_LIMIT:Number(options.limit);
  const limit=Number.isFinite(rawLimit)?Math.max(200,Math.min(MAX_READ_LIMIT,Math.trunc(rawLimit))):DEFAULT_READ_LIMIT;
  const query=typeof options.query==='string'?options.query.trim():'';
  if(query){
    const lower=text.toLowerCase(),needle=query.toLowerCase();
    const matches:Array<{offset:number;excerpt:string}>=[];
    let pos=0;
    while(pos<lower.length&&matches.length<20){
      const idx=lower.indexOf(needle,pos);
      if(idx<0)break;
      const start=Math.max(0,idx-160),end=Math.min(text.length,idx+needle.length+160);
      matches.push({offset:idx,excerpt:text.slice(start,end)});
      pos=idx+Math.max(1,needle.length);
    }
    const joined=matches.map(m=>`[@${m.offset}] ${m.excerpt}`).join('\n---\n');
    return {text:joined,totalChars:text.length,offset:0,limit,hasMore:false,nextOffset:null,matches};
  }
  const offset=Number.isFinite(Number(options.offset))?Math.max(0,Math.trunc(Number(options.offset))):0;
  const slice=text.slice(offset,offset+limit);
  const nextOffset=offset+slice.length;
  return {
    text:slice,
    totalChars:text.length,
    offset,
    limit,
    hasMore:nextOffset<text.length,
    nextOffset:nextOffset<text.length?nextOffset:null,
  };
}

class MemoryResourceStore{
  private records=new Map<string,Map<number,ResourceDescriptor>>();
  private byCall=new Map<string,{resourceId:string;version:number}>();
  private bySource=new Map<string,string>();
  private pins=new Set<string>();

  call(method:string,args:any):any{
    if(method==='resourceByCall'){
      const hit=this.byCall.get(`${args.callId}:${args.outputIndex??0}`);
      return hit?this.records.get(hit.resourceId)?.get(hit.version)??null:null;
    }
    if(method==='resourceBySource'){
      const id=this.bySource.get(`${args.profileId??''}:${args.chatId}:${args.provider}:${args.sourceKey}`);
      if(!id)return null;
      const vers=this.records.get(id);
      if(!vers?.size)return null;
      const latest=Math.max(...vers.keys());
      return vers.get(latest)??null;
    }
    if(method==='resourceGet'){
      const vers=this.records.get(args.resourceId);
      if(!vers?.size)return null;
      const ver=Number.isInteger(args.version)&&args.version>0?args.version:Math.max(...vers.keys());
      return vers.get(ver)??null;
    }
    if(method==='resourceRegister'){
      const callKey=args.callId?`${args.callId}:${args.outputIndex??0}`:'';
      if(callKey&&this.byCall.has(callKey)){
        const hit=this.byCall.get(callKey)!;
        return this.records.get(hit.resourceId)?.get(hit.version);
      }
      const now=Date.now();
      const sKey=args.sourceKey?`${args.profileId??''}:${args.chatId}:${args.provider}:${args.sourceKey}`:'';
      const existingId=sKey?this.bySource.get(sKey):args.resourceId;
      const resourceId=existingId||args.resourceId||randomUUID();
      const vers=this.records.get(resourceId)??new Map<number,ResourceDescriptor>();
      const nextVer=args.hasContent===false?(vers.size?Math.max(...vers.keys()):0):(vers.size?Math.max(...vers.keys())+1:1);
      const desc:ResourceDescriptor={
        resourceId,
        version:nextVer,
        profileId:String(args.profileId??''),
        chatId:String(args.chatId??''),
        runId:String(args.runId??''),
        parentRunId:args.parentRunId?String(args.parentRunId):'',
        provider:args.provider,
        sourceKey:String(args.sourceKey??''),
        name:String(args.name??'resource'),
        mimeType:String(args.mimeType??'application/octet-stream'),
        capabilities:Array.isArray(args.capabilities)?args.capabilities:[],
        status:args.status??'ready',
        trustLevel:args.trustLevel??'unverified_external',
        hostSaved:args.hostSaved!==false,
        contentVerified:args.contentVerified===true,
        origin:args.origin??{provider:args.provider},
        latestVersion:nextVer,
        sizeBytes:Number(args.sizeBytes??0),
        charCount:args.charCount??null,
        digest:String(args.digest??''),
        storageKind:String(args.storageKind??args.provider),
        storageRef:String(args.storageRef??''),
        representation:String(args.representation??'original'),
        derivedFromResourceId:args.derivedFromResourceId??'',
        derivedFromVersion:args.derivedFromVersion??0,
        preview:String(args.preview??''),
        lastUsedAt:now,
        useCount:1,
        createdAt:now,
        updatedAt:now,
      };
      vers.set(nextVer,desc);
      this.records.set(resourceId,vers);
      if(sKey)this.bySource.set(sKey,resourceId);
      if(callKey)this.byCall.set(callKey,{resourceId,version:nextVer});
      if(args.holderKind&&args.holderId)this.pins.add(`${resourceId}:${nextVer}:${args.holderKind}:${args.holderId}`);
      return desc;
    }
    if(method==='resourceList'){
      const out:ResourceDescriptor[]=[];
      for(const vers of this.records.values()){
        const latest=Math.max(...vers.keys());
        const d=vers.get(latest);
        if(d&&d.profileId===(args.profileId??'')&&d.chatId===args.chatId&&d.status!=='deleted')out.push(d);
      }
      return out.sort((a,b)=>b.updatedAt-a.updatedAt);
    }
    if(method==='resourceUpdateStatus'){
      const vers=this.records.get(args.resourceId);
      if(vers)for(const d of vers.values()){d.status=args.status;d.updatedAt=Date.now();}
      return true;
    }
    if(method==='resourcePin'){
      this.pins.add(`${args.resourceId}:${args.version}:${args.holderKind}:${args.holderId}`);
      return true;
    }
    if(method==='resourceTouch'){
      const d=this.records.get(args.resourceId)?.get(args.version);
      if(!d)return false;
      d.lastUsedAt=Date.now();
      d.useCount=(d.useCount??0)+1;
      return true;
    }
    if(method==='resourceStaleCompactOps'){
      const ops=new Set<string>();
      for(const pin of this.pins){
        const parts=pin.split(':');
        if(parts[2]==='compact_temp'&&parts[3])ops.add(parts[3]);
      }
      return [...ops];
    }
    if(method==='resourceReleaseOperation'){
      const opId=String(args?.operationId??'');
      const suffix=`:compact_temp:${opId}`;
      const owned:Array<{resourceId:string;version:number}>=[];
      for(const pin of [...this.pins]){
        if(pin.endsWith(suffix)){
          this.pins.delete(pin);
          const [resourceId,verStr]=pin.split(':');
          owned.push({resourceId,version:Number(verStr)});
        }
      }
      const removedBlobs:string[]=[];
      const removedToolResults:Array<{chatId:string;ref:string}>=[];
      for(const item of owned){
        const prefix=`${item.resourceId}:${item.version}:`;
        const stillPinned=[...this.pins].some(p=>p.startsWith(prefix));
        if(stillPinned)continue;
        const d=this.records.get(item.resourceId)?.get(item.version);
        if(!d)continue;
        if(d.storageKind==='resource_blob'&&d.storageRef)removedBlobs.push(d.storageRef);
        if(d.storageKind==='tool_result'&&d.storageRef)removedToolResults.push({chatId:d.chatId,ref:d.storageRef});
        this.records.get(item.resourceId)?.delete(item.version);
      }
      return {removedBlobs,removedToolResults};
    }
    if(method==='resourceReleaseRun')return {removedBlobs:[]};
    if(method==='resourceMarkDeleted'){
      const vers=this.records.get(args.resourceId);
      if(vers)for(const d of vers.values())d.status='deleted';
      return true;
    }
    if(method==='resourceRemoveChat'){
      for(const [id,vers] of this.records.entries()){
        const first=vers.values().next().value;
        if(first?.chatId===args.chatId)this.records.delete(id);
      }
      return {removedBlobs:[]};
    }
    return null;
  }
}

export class ResourceService{
  private providers=new Map<ResourceProviderId,ResourceProvider>();
  private memory=new MemoryResourceStore();

  constructor(
    private blobDirectory:string,
    private repository?:Repository,
    private deps:{toolResults?:ToolResults;artifacts?:ArtifactsStore;images?:ChatImages}={},
  ){
    this.registerDefaultProviders();
  }

  private dbCall(method:string,args:any):Promise<any>|any{
    return this.repository?this.repository.call(method,args):this.memory.call(method,args);
  }

  registerProvider(provider:ResourceProvider){
    this.providers.set(provider.id,provider);
  }

  private registerDefaultProviders(){
    if(this.deps.toolResults){
      const tr=this.deps.toolResults;
      this.registerProvider({
        id:'tool_result',
        read:async(ctx,desc,options)=>{
          const res=await tr.read(ctx.chatId,desc.storageRef,{offset:options.offset,limit:options.limit,query:options.query});
          return {
            ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:desc.mimeType},
            descriptor:desc,
            text:res.content,
            mimeType:desc.mimeType,
            totalChars:res.totalChars,
            offset:res.offset,
            limit:res.limit,
            hasMore:res.hasMore,
            nextOffset:res.nextOffset,
          };
        },
      });
    }
    if(this.deps.images){
      const imgs=this.deps.images;
      this.registerProvider({
        id:'chat_image',
        read:async(ctx,desc,options)=>{
          const orig=await imgs.original(ctx.chatId,desc.storageRef);
          if(options.encoding==='utf8'){
            return {
              ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:orig.mimeType},
              descriptor:desc,
              dataBase64:orig.bytes.toString('base64'),
              mimeType:orig.mimeType,
            };
          }
          return {
            ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:orig.mimeType},
            descriptor:desc,
            dataBase64:orig.bytes.toString('base64'),
            mimeType:orig.mimeType,
          };
        },
        materialize:async(ctx,desc)=>{
          const orig=await imgs.original(ctx.chatId,desc.storageRef);
          return {
            ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:orig.mimeType},
            descriptor:desc,
            bytes:orig.bytes,
          };
        },
      });
    }
    if(this.deps.artifacts){
      const art=this.deps.artifacts;
      this.registerProvider({
        id:'workspace',
        read:async(ctx,desc,options)=>{
          const filePath=await art.resolveExisting(ctx.chatId,desc.storageRef||desc.name);
          const buf=await readFile(filePath);
          if(options.encoding==='base64'||(!desc.mimeType.startsWith('text/')&&!desc.mimeType.includes('json'))){
            return {
              ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:desc.mimeType},
              descriptor:desc,
              dataBase64:buf.toString('base64'),
              mimeType:desc.mimeType,
            };
          }
          const text=buf.toString('utf8');
          const sliced=textSliceAndSearch(text,options);
          return {
            ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:desc.mimeType},
            descriptor:desc,
            ...sliced,
            mimeType:desc.mimeType,
          };
        },
        materialize:async(ctx,desc)=>({
          ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:desc.mimeType},
          descriptor:desc,
          path:await art.resolveExisting(ctx.chatId,desc.storageRef||desc.name),
        }),
      });
    }
  }

  private assertScope(ctx:ResourceContext,desc:ResourceDescriptor){
    if(desc.status==='deleted')throw new Error('资源已删除');
    if(desc.profileId!==(ctx.profileId??'')||desc.chatId!==ctx.chatId){
      throw new Error('无权访问其他身份或会话的资源');
    }
    // Sibling subagents cannot read each other's run-scoped temporary resources unless exported or session-scoped.
    if(
      desc.parentRunId&&
      ctx.parentRunId&&
      desc.runId!==ctx.runId&&
      !['workspace','chat_image'].includes(desc.provider)
    ){
      throw new Error('无权访问其他子任务的隔离资源');
    }
  }

  private blobPath(chatId:string,resourceId:string,version:number){
    const chatHash=createHash('sha256').update(chatId).digest('hex');
    return path.join(path.resolve(this.blobDirectory),chatHash,`${resourceId}-v${version}.bin`);
  }

  async recoverOrphans(){
    const base=path.resolve(this.blobDirectory);
    await mkdir(base,{recursive:true});
    const entries=await readdir(base,{withFileTypes:true}).catch(()=>[]);
    for(const entry of entries){
      if(entry.isFile()&&entry.name.startsWith('.tmp-')){
        await rm(path.join(base,entry.name),{force:true}).catch(()=>{});
      }
    }
    const staleOps:string[]=await Promise.resolve(this.dbCall('resourceStaleCompactOps',{})).catch(()=>[]);
    for(const opId of staleOps){
      await this.releaseCompactOperation(opId).catch(()=>{});
    }
  }

  async register(ctx:ResourceContext,input:ResourceRegisterInput):Promise<ResourceDescriptor>{
    const callId=(input.callId||'').trim();
    const outputIndex=Number.isInteger(input.outputIndex)?input.outputIndex!:0;
    if(callId){
      const existing=await this.dbCall('resourceByCall',{callId,outputIndex});
      if(existing)return existing;
    }

    let storageKind=input.storageKind??input.provider;
    let storageRef=input.storageRef??'';
    let sizeBytes=Number(input.sizeBytes??0);
    let charCount:number|null=input.charCount??null;
    let digest=input.digest??'';
    let preview=input.preview??'';
    let tempBlobPath='';
    let finalBlobPath='';

    if(input.content!==undefined){
      const buf=typeof input.content==='string'?Buffer.from(input.content,'utf8'):input.content;
      if(buf.length>MAX_BLOB_BYTES)throw new Error('资源内容超过 20 MiB 上限');
      sizeBytes=buf.length;
      digest=sha256(buf);
      if(typeof input.content==='string'){
        charCount=input.content.length;
        if(!preview)preview=input.content.slice(0,300);
      }
      if(!storageRef){
        storageKind='resource_blob';
        const tempId=randomUUID();
        const base=path.resolve(this.blobDirectory);
        await mkdir(base,{recursive:true});
        tempBlobPath=path.join(base,`.tmp-${tempId}`);
        await writeFile(tempBlobPath,buf,{flag:'wx'});
        const existingSource=input.sourceKey
          ?await this.dbCall('resourceBySource',{profileId:ctx.profileId??'',chatId:ctx.chatId,provider:input.provider,sourceKey:input.sourceKey})
          :null;
        const targetId=input.resourceId||existingSource?.resourceId||randomUUID();
        const targetVersion=existingSource?(existingSource.latestVersion+1):1;
        finalBlobPath=this.blobPath(ctx.chatId,targetId,targetVersion);
        await mkdir(path.dirname(finalBlobPath),{recursive:true});
        await rename(tempBlobPath,finalBlobPath);
        tempBlobPath='';
        storageRef=finalBlobPath;
        input={...input,resourceId:targetId};
      }
    }

    try{
      return await this.dbCall('resourceRegister',{
        resourceId:input.resourceId,
        profileId:ctx.profileId??'',
        chatId:ctx.chatId,
        runId:ctx.runId,
        parentRunId:ctx.parentRunId??'',
        provider:input.provider,
        sourceKey:input.sourceKey??'',
        name:input.name,
        mimeType:input.mimeType??'application/octet-stream',
        capabilities:input.capabilities??['read'],
        status:input.status??(input.content===undefined&&!storageRef?'pending':'ready'),
        trustLevel:input.trustLevel??'unverified_external',
        hostSaved:input.hostSaved??true,
        contentVerified:input.contentVerified??false,
        origin:{provider:input.provider,...(input.origin??{}),...(callId?{callId,outputIndex}:{})},
        callId,
        outputIndex,
        hasContent:input.content!==undefined||Boolean(storageRef),
        sizeBytes,
        charCount,
        digest,
        storageKind,
        storageRef,
        representation:input.representation??'original',
        derivedFromResourceId:input.derivedFrom?.resourceId??'',
        derivedFromVersion:input.derivedFrom?.version??0,
        preview,
        holderKind:input.holderKind??'run_temp',
        holderId:input.holderId??ctx.runId,
      });
    }catch(error){
      if(tempBlobPath)await rm(tempBlobPath,{force:true}).catch(()=>{});
      if(finalBlobPath)await rm(finalBlobPath,{force:true}).catch(()=>{});
      throw error;
    }
  }

  async resolve(
    ctx:ResourceContext,
    input:ResourceRef|{resourceId:string;version?:number}|{resultRef?:string;artifactName?:string;attachmentId?:string;imageRef?:string},
  ):Promise<ResourceDescriptor>{
    if('resourceId' in input&&typeof input.resourceId==='string'&&input.resourceId){
      const desc:ResourceDescriptor|null=await this.dbCall('resourceGet',{resourceId:input.resourceId,version:input.version});
      if(!desc)throw new Error('资源或指定版本不存在');
      this.assertScope(ctx,desc);
      return desc;
    }
    const legacy=input as {resultRef?:string;artifactName?:string;attachmentId?:string;imageRef?:string};
    if((legacy.attachmentId||legacy.imageRef)&&this.deps.images){
      const imgId=(legacy.attachmentId||legacy.imageRef)!;
      const existing=await this.dbCall('resourceBySource',{profileId:ctx.profileId??'',chatId:ctx.chatId,provider:'chat_image',sourceKey:`chat_image:${imgId}`});
      if(existing){this.assertScope(ctx,existing);return existing;}
      const meta=await this.deps.images.meta(ctx.chatId,imgId);
      return this.register(ctx,{
        provider:'chat_image',
        sourceKey:`chat_image:${imgId}`,
        name:meta.name||'image',
        mimeType:meta.mimeType||'image/png',
        capabilities:['read','preview','mount'],
        trustLevel:'user_provided',
        storageKind:'chat_image',
        storageRef:imgId,
      });
    }
    if(legacy.resultRef&&this.deps.toolResults){
      const existing=await this.dbCall('resourceBySource',{profileId:ctx.profileId??'',chatId:ctx.chatId,provider:'tool_result',sourceKey:`tool_result:${legacy.resultRef}`});
      if(existing){this.assertScope(ctx,existing);return existing;}
      const read=await this.deps.toolResults.read(ctx.chatId,legacy.resultRef,{limit:200});
      return this.register(ctx,{
        provider:'tool_result',
        sourceKey:`tool_result:${legacy.resultRef}`,
        name:`tool-result-${legacy.resultRef.slice(0,8)}.txt`,
        mimeType:'text/plain; charset=utf-8',
        capabilities:['read','search','mount'],
        trustLevel:'unverified_external',
        storageKind:'tool_result',
        storageRef:legacy.resultRef,
        preview:read.content.slice(0,300),
      });
    }
    if(legacy.artifactName&&this.deps.artifacts){
      const existing=await this.dbCall('resourceBySource',{profileId:ctx.profileId??'',chatId:ctx.chatId,provider:'workspace',sourceKey:`workspace:${legacy.artifactName}`});
      if(existing){this.assertScope(ctx,existing);return existing;}
      const filePath=await this.deps.artifacts.resolveExisting(ctx.chatId,legacy.artifactName);
      const st=await stat(filePath);
      return this.register(ctx,{
        provider:'workspace',
        sourceKey:`workspace:${legacy.artifactName}`,
        name:legacy.artifactName,
        mimeType:'application/octet-stream',
        capabilities:['read','search','preview','parse','mount','submit'],
        trustLevel:'host_generated',
        storageKind:'artifact',
        storageRef:legacy.artifactName,
        content:st.size<=MAX_BLOB_BYTES?await readFile(filePath):undefined,
      });
    }
    throw new Error('无效资源引用');
  }

  private async touchIfAgentRead(desc:ResourceDescriptor,options:ResourceReadOptions){
    if(options.purpose==='maintenance'||options.purpose==='summary')return;
    await Promise.resolve(this.dbCall('resourceTouch',{resourceId:desc.resourceId,version:desc.version})).catch(()=>{});
  }

  async touch(ctx:ResourceContext,resourceId:string,version?:number){
    const desc=await this.resolve(ctx,{resourceId,version});
    await this.dbCall('resourceTouch',{resourceId:desc.resourceId,version:desc.version});
    return true;
  }

  async read(ctx:ResourceContext,refOrLegacy:any,options:ResourceReadOptions={}):Promise<ResourceReadResult>{
    const desc=await this.resolve(ctx,refOrLegacy);
    if(desc.status==='access_revoked')throw new Error('资源访问权限已被撤销');
    if(desc.status==='source_unavailable')throw new Error('资源来源当前不可用');
    if(desc.status==='pending'||options.refresh){
      const provider=this.providers.get(desc.provider);
      if(!provider?.resolvePending){
        await this.dbCall('resourceUpdateStatus',{resourceId:desc.resourceId,status:'source_unavailable'});
        throw new Error('资源来源不可用');
      }
      if(desc.origin.server&&desc.origin.account!==undefined&&ctx.isAccountAllowed&&!ctx.isAccountAllowed(desc.origin.server,desc.origin.account)){
        await this.dbCall('resourceUpdateStatus',{resourceId:desc.resourceId,status:'access_revoked'});
        throw new Error('资源关联账户访问权限已撤销');
      }
      const resolved=await provider.resolvePending(ctx,desc);
      const updated=await this.register(ctx,{
        resourceId:desc.resourceId,
        provider:desc.provider,
        sourceKey:desc.sourceKey,
        name:resolved.name??desc.name,
        mimeType:resolved.mimeType??desc.mimeType,
        capabilities:desc.capabilities,
        trustLevel:desc.trustLevel,
        origin:desc.origin,
        content:resolved.content,
      });
      return this.read(ctx,{resourceId:updated.resourceId,version:updated.version},{...options,refresh:false});
    }

    if(desc.storageKind==='resource_blob'&&desc.storageRef){
      const buf=await readFile(desc.storageRef);
      if(options.encoding==='base64'||(!desc.mimeType.startsWith('text/')&&!desc.mimeType.includes('json'))){
        await this.touchIfAgentRead(desc,options);
        return {
          ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:desc.mimeType},
          descriptor:desc,
          dataBase64:buf.toString('base64'),
          mimeType:desc.mimeType,
        };
      }
      const sliced=textSliceAndSearch(buf.toString('utf8'),options);
      await this.touchIfAgentRead(desc,options);
      return {
        ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:desc.mimeType},
        descriptor:desc,
        ...sliced,
        mimeType:desc.mimeType,
      };
    }

    const provider=this.providers.get(desc.provider);
    if(!provider?.read)throw new Error(`资源提供器 ${desc.provider} 不支持读取`);
    const result=await provider.read(ctx,desc,options);
    await this.touchIfAgentRead(desc,options);
    return result;
  }

  async list(ctx:ResourceContext,filter:{provider?:ResourceProviderId;limit?:number}={}):Promise<ResourceDescriptor[]>{
    const rows:ResourceDescriptor[]=await this.dbCall('resourceList',{profileId:ctx.profileId??'',chatId:ctx.chatId});
    const filtered=rows.filter(d=>{
      if(filter.provider&&d.provider!==filter.provider)return false;
      try{this.assertScope(ctx,d);return true;}catch{return false;}
    });
    const limit=typeof filter.limit==='number'&&filter.limit>0?Math.min(100,filter.limit):50;
    return filtered.slice(0,limit);
  }

  async materialize(ctx:ResourceContext,refOrLegacy:any):Promise<ResourceMaterialized>{
    const desc=await this.resolve(ctx,refOrLegacy);
    if(desc.storageKind==='resource_blob'&&desc.storageRef){
      return {
        ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:desc.mimeType},
        descriptor:desc,
        path:desc.storageRef,
        bytes:await readFile(desc.storageRef),
      };
    }
    const provider=this.providers.get(desc.provider);
    if(provider?.materialize)return provider.materialize(ctx,desc);
    const readRes=await this.read(ctx,{resourceId:desc.resourceId,version:desc.version});
    const bytes=readRes.dataBase64?Buffer.from(readRes.dataBase64,'base64'):Buffer.from(readRes.text??'','utf8');
    return {
      ref:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:desc.mimeType},
      descriptor:desc,
      bytes,
    };
  }

  async importPlaywrightOutput(
    ctx:ResourceContext,
    outputDir:string,
    runId:string,
    fileRef:string,
    callId?:string,
    outputIndex=0,
  ):Promise<ResourceDescriptor>{
    const runRoot=await realpath(path.resolve(outputDir,runId));
    const candidate=path.isAbsolute(fileRef)?fileRef:path.resolve(runRoot,fileRef.replace(/^.*[\\/]playwright-mcp-output[\\/][^\\/]+[\\/]/,''));
    const resolved=await realpath(candidate);
    if(resolved!==runRoot&&!resolved.startsWith(runRoot+path.sep)){
      throw new Error('Playwright 输出文件路径越界');
    }
    const st=await stat(resolved);
    if(!st.isFile()||st.size>MAX_BLOB_BYTES){
      throw new Error('Playwright 输出文件无效或超过大小上限');
    }
    const bytes=await readFile(resolved);
    const ext=path.extname(resolved).toLowerCase();
    const mimeType=ext==='.json'?'application/json; charset=utf-8'
      :ext==='.png'?'image/png'
      :ext==='.jpg'||ext==='.jpeg'?'image/jpeg'
      :ext==='.md'?'text/markdown; charset=utf-8'
      :ext==='.csv'?'text/csv; charset=utf-8'
      :ext==='.txt'||ext==='.log'?'text/plain; charset=utf-8'
      :'application/octet-stream';
    const isText=mimeType.startsWith('text/')||mimeType.includes('json');
    return this.register(ctx,{
      provider:'playwright_output',
      sourceKey:`playwright_output:${path.basename(resolved)}`,
      name:path.basename(resolved),
      mimeType,
      capabilities:isText?['read','search','mount']:['read','preview','mount'],
      trustLevel:'unverified_external',
      callId,
      outputIndex,
      origin:{provider:'playwright_output',uri:resolved},
      content:isText?bytes.toString('utf8'):bytes,
      holderKind:'run_temp',
      holderId:ctx.runId,
    });
  }

  async pin(resourceId:string,version:number,holderKind:string,holderId:string,chatId:string,runId=''){
    return this.dbCall('resourcePin',{resourceId,version,holderKind,holderId,chatId,runId});
  }

  private inflightToolSaves=new Map<string,Promise<any>>();

  async saveToolResultIdempotent(
    ctx:ResourceContext,
    input:{
      tool:unknown;
      content:string;
      callId?:string;
      outputIndex?:number;
      holderKind?:'message'|'run_temp'|'compact_temp';
      holderId?:string;
    },
  ){
    if(!this.deps.toolResults)throw new Error('结果外存功能未配置');
    const callId=(input.callId||'').trim();
    const outputIndex=Number.isInteger(input.outputIndex)?input.outputIndex!:0;
    const lockKey=callId?`${ctx.profileId??''}:${ctx.chatId}:${callId}:${outputIndex}`:'';
    const execute=async()=>{
      const digest=sha256(Buffer.from(input.content,'utf8'));
      const bytes=Buffer.byteLength(input.content,'utf8');
      if(callId){
        const existing:ResourceDescriptor|null=await this.dbCall('resourceByCall',{callId,outputIndex});
        if(existing){
          this.assertScope(ctx,existing);
          if(existing.digest&&existing.digest!==digest){
            throw new Error('同一工具调用幂等键对应不同内容，拒绝复用');
          }
          if(input.holderKind&&input.holderId){
            await this.pin(existing.resourceId,existing.version,input.holderKind,input.holderId,ctx.chatId,ctx.runId);
          }
          return {
            ref:existing.storageRef,
            tool:existing.name,
            totalChars:existing.charCount??input.content.length,
            bytes:existing.sizeBytes||bytes,
            resource:{resourceId:existing.resourceId,version:existing.version,status:existing.status,name:existing.name,mimeType:existing.mimeType},
          };
        }
      }
      const saved=await this.deps.toolResults!.save(ctx.chatId,input.tool,input.content);
      try{
        const desc=await this.register(ctx,{
          provider:'tool_result',
          sourceKey:`tool_result:${saved.ref}`,
          name:`${saved.tool}-${saved.ref.slice(0,8)}.txt`,
          mimeType:'text/plain; charset=utf-8',
          capabilities:['read','search','mount'],
          trustLevel:'unverified_external',
          callId:callId||undefined,
          outputIndex,
          storageKind:'tool_result',
          storageRef:saved.ref,
          sizeBytes:saved.bytes,
          charCount:saved.totalChars,
          digest,
          preview:input.content.slice(0,300),
          holderKind:input.holderKind??'run_temp',
          holderId:input.holderId??ctx.runId,
        });
        return {...saved,resource:{resourceId:desc.resourceId,version:desc.version,status:desc.status,name:desc.name,mimeType:desc.mimeType}};
      }catch(err){
        await this.deps.toolResults!.remove(ctx.chatId,saved.ref).catch(()=>{});
        throw err;
      }
    };
    if(!lockKey)return execute();
    const prev=this.inflightToolSaves.get(lockKey)??Promise.resolve();
    const next=prev.catch(()=>{}).then(execute);
    const tracked=next.finally(()=>{
      if(this.inflightToolSaves.get(lockKey)===tracked)this.inflightToolSaves.delete(lockKey);
    });
    this.inflightToolSaves.set(lockKey,tracked);
    return tracked;
  }

  async releaseCompactOperation(operationId:string){
    const res=await this.dbCall('resourceReleaseOperation',{operationId});
    for(const p of res?.removedBlobs??[]){
      await rm(p,{force:true}).catch(()=>{});
    }
    for(const tr of res?.removedToolResults??[]){
      if(this.deps.toolResults)await this.deps.toolResults.remove(tr.chatId,tr.ref).catch(()=>{});
    }
  }

  async releaseRunTemp(runId:string){
    const res=await this.dbCall('resourceReleaseRun',{runId});
    for(const p of res?.removedBlobs??[]){
      await rm(p,{force:true}).catch(()=>{});
    }
  }

  async removeChat(chatId:string){
    const res=await this.dbCall('resourceRemoveChat',{chatId});
    for(const p of res?.removedBlobs??[]){
      await rm(p,{force:true}).catch(()=>{});
    }
    const chatDir=path.join(path.resolve(this.blobDirectory),createHash('sha256').update(chatId).digest('hex'));
    await rm(chatDir,{recursive:true,force:true}).catch(()=>{});
  }
}
