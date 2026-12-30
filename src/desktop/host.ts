import {createHash,randomUUID} from 'node:crypto';
import {renameSync,unlinkSync,existsSync,mkdirSync,readFileSync,writeFileSync} from 'node:fs';
import path from 'node:path';
import {BrowserTools,handoffPageUrl} from './browser-tools.js';
import {buildTabContext,MAX_SHARED_TABS,sanitizeOrigin,type SharedTabGrant} from './tabs.js';
import type {Tabs} from './tabs.js';
import {builtinPackages,type BuiltinSkillPackage,type PngToolEffect,type PngTransferItem} from './builtin-packages.js';
import {fetchValidatedPngBytes} from './downloads.js';
import type {ChatImages} from './chat-images.js';
import type {ToolResults} from './tool-results.js';
import {type ArtifactsStore} from './artifacts.js';
import {ResourceService} from './resource-service.js';
import {WorkspaceSandbox} from './workspace-exec.js';
import {matchesResearchSource} from './research-scope.js';
import {handleWorkspaceHostMethod,WORKSPACE_HOST_METHODS} from './host-workspace.js';
import {BROWSER_HOST_METHODS,handleBrowserHostMethod} from './host-browser.js';
import {browserExecutionError,type BrowserExecutionProvider} from './browser-mcp-host.js';
import {BuiltinMcpRegistry,type BuiltinMcpService} from './builtin-mcp.js';
import type {BrowserOperationScope} from './tool-capabilities.js';
import {classifyHttpResponse} from './web-tools.js';

interface PngDownloads {
  directory():string;
  save(url:string,filename:string,signal:AbortSignal,beforePublish?:(target:string,digest:string)=>void):Promise<unknown>;
  fetchBytes?(url:string,filename:string,signal:AbortSignal):Promise<Buffer>;
}
class EffectUncertainError extends Error { readonly code="EFFECT_UNCERTAIN"; }
interface EffectTicket {binding:string;id:string;runId:string;server:string;tool:string;saveTo:'resource'|'downloads';operationId:string}
interface EffectJournalItem {
  binding?:string;
  itemId:string;
  saveTo:'resource'|'downloads';
  filename:string;
  sourceKey:string;
  expectedTarget?:string;
  expectedDigest?:string;
  status:'pending'|'confirmed'|'uncertain';
  receipt?:unknown;
  reason?:string;
}
function resolveEffectSaveTarget(
  requestedSaveTo:unknown,
  defaultSaveTo:'resource'|'downloads'|undefined,
  hasResources:boolean,
  hasDownloads:boolean,
):'resource'|'downloads'{
  if(requestedSaveTo!==undefined&&requestedSaveTo!==null&&requestedSaveTo!==''){
    if(requestedSaveTo!=='resource'&&requestedSaveTo!=='downloads'){
      throw new Error('无效的保存位置：仅支持 resource 或 downloads');
    }
    if(requestedSaveTo==='resource'&&!hasResources){
      throw new Error('受控任务资源区不可用，无法保存到 resource');
    }
    if(requestedSaveTo==='downloads'&&!hasDownloads){
      throw new Error('桌面下载能力不可用，无法保存到 downloads');
    }
    return requestedSaveTo;
  }
  const preferred=defaultSaveTo??'downloads';
  if(preferred==='resource'){
    if(hasResources)return 'resource';
    if(hasDownloads)return 'downloads';
    throw new Error('受控任务资源区与桌面下载能力均不可用');
  }
  if(hasDownloads)return 'downloads';
  throw new Error('桌面下载能力不可用');
}
const effectScopePrefix=(server:string)=>'mcp-effect:'+encodeURIComponent(server)+':';
const toolScopeServer=(scope:string)=>{
  if(!scope.startsWith('mcp-tool:'))return undefined;
  try{return JSON.parse(scope.slice(9))[0];}catch{return undefined;}
};

interface BrowserOpGrant {
  scope: BrowserOperationScope;
  profileId: string;
  tabId: string;
  grantedAt: number;
}

interface ActiveRun {
  runId:string;
  chatId:string;
  profileId:string;
  initialTabId:string;
  target:{tabId:string};
  workTabId?:string;
  workerWorkTabs?:Map<string,string>;
  agentTabs:Set<string>;
  browserOpGrants:Map<string,BrowserOpGrant>;
  webResponses:Map<string,{status:number;retryAt?:number;requestStatus?:string;contentStatus?:string;retryable?:boolean;retryAfterMs?:number;attempts?:number;blockedReason?:string}>;
  originNetworkErrors:Map<string,{count:number;code:string;lastError:string}>;
  sourcePreference?:{mode:'prefer'|'only';sources:string[]};
  workerControllers?:Map<string,AbortController>;
  sharedTabGrants:Map<string,string>;
  revokedSharedTabs:Set<string>;
  handoffPending?:boolean;
  handoffTab?:ReturnType<Tabs['get']>;
  handedOffTabs?:Set<string>;
  browserVisibleActive?:boolean;
  controller:AbortController;
  effectTicket?:EffectTicket;
}

interface PendingPermission {
  id:string;
  runId:string;
  tabId:string;
  chatId:string;
  scope:string;
  detail:string;
  critical?:boolean;
  resolve:(choice:string)=>void;
}

export class DesktopHost {
  private actives=new Map<string,ActiveRun>();
  private permissions:PendingPermission[]=[];
  private grants=new Map<string,Set<string>>();
  private owners=new Map<string,string>();
  private tabLocks=new Map<string,Promise<void>>();
  private effectJournal=new Map<string,Record<string,EffectJournalItem>>();
  private tools:BrowserTools;
  readonly builtinMcp=new BuiltinMcpRegistry();
  private get browserProvider():BrowserExecutionProvider|undefined{
    return this.builtinMcp.get('playwright') as BrowserExecutionProvider|undefined;
  }
  constructor(private tabs:Tabs,private changed:()=>void,private waiting:(runId:string,waiting:boolean)=>void,private mcpEnabled:(id:string)=>boolean,
    private downloads?:PngDownloads,private packages:readonly BuiltinSkillPackage[]=builtinPackages,private isFullAccess:()=>boolean=()=>false,private images?:ChatImages,private toolResults?:ToolResults,private artifacts?:ArtifactsStore,readonly sandbox=new WorkspaceSandbox(),readonly resources:ResourceService=new ResourceService(path.join(process.cwd(),'.dv-resources'),undefined,{toolResults,artifacts,images}),private effectJournalPath?:string){this.tools=new BrowserTools(tabs);this.loadEffectJournal();}
  private resolvedEffectJournalPath():string|undefined{
    if(this.effectJournalPath)return this.effectJournalPath;
    const res=this.resources as unknown as {blobDirectory?:string;root?:string}|undefined;
    const dir=res?.blobDirectory||res?.root;
    return typeof dir==='string'&&dir?path.join(dir,'effect-journal.json'):undefined;
  }
  private journalInvalid=false;
  private loadEffectJournal(){
    const file=this.resolvedEffectJournalPath();
    if(!file||!existsSync(file))return;
    try{
      const raw=JSON.parse(readFileSync(file,'utf8')) as Record<string,Record<string,EffectJournalItem>>;
      if(!raw||typeof raw!=='object'||Array.isArray(raw))throw new Error('Invalid journal');
      for(const [opId,entries] of Object.entries(raw)){
        if(!entries||typeof entries!=='object'||Array.isArray(entries))throw new Error('Invalid operation');
        for(const [id,item] of Object.entries(entries)){
          if(item?.itemId!==id||!['confirmed','pending','uncertain'].includes(item.status))throw new Error('Invalid receipt');
        }
        this.effectJournal.set(opId,entries);
      }
    }catch{
      this.journalInvalid=true;
    }
  }
  private persistEffectJournal(next:Map<string,Record<string,EffectJournalItem>>){
    const file=this.resolvedEffectJournalPath();
    if(!file||this.journalInvalid)throw new EffectUncertainError('Effect journal unavailable');
    mkdirSync(path.dirname(file),{recursive:true});
    const temp=file+'.'+randomUUID()+'.tmp';
    try{
      writeFileSync(temp,JSON.stringify(Object.fromEntries(next)),{encoding:'utf8',flag:'wx',flush:true});
      renameSync(temp,file);
    }finally{
      if(existsSync(temp))unlinkSync(temp);
    }
    this.effectJournal=next;
  }
  private getJournalItem(operationId:string,itemId:string):EffectJournalItem|undefined{
    return this.effectJournal.get(operationId)?.[itemId];
  }
  private setJournalItem(operationId:string,entry:EffectJournalItem){
    const next=new Map(this.effectJournal);
    next.set(operationId,{...next.get(operationId),[entry.itemId]:entry});
    try{this.persistEffectJournal(next);}
    catch(error){
      if(entry.status!=='pending')throw new EffectUncertainError('Receipt persistence failed');
      throw error;
    }
  }
  setBrowserProvider(provider?:BrowserExecutionProvider){
    if(!provider){
      this.builtinMcp.unregister('playwright');
      return;
    }
    if(typeof (provider as Partial<BuiltinMcpService>).id==='string'){
      this.builtinMcp.register(provider as unknown as BuiltinMcpService);
      return;
    }
    const adapted:BuiltinMcpService&BrowserExecutionProvider={
      id:'playwright',
      name:'Playwright MCP',
      version:'0.0.88',
      status:'ready',
      connect:async()=>{},
      listTools:()=>provider.listTools(),
      call:(target,name,args,signal,context)=>provider.call(target as any,name,args,signal,context as any),
      release:(runId)=>provider.release(runId),
      dispose:async()=>{},
      ...(provider.hasTool?{hasTool:(name:string)=>provider.hasTool!(name)}:{}),
      ...(provider.invalidateTab?{invalidateTab:(tabId:string,opts?:{clearQuarantine?:boolean})=>provider.invalidateTab!(tabId,opts)}:{}),
      ...(provider.clearTabQuarantine?{clearTabQuarantine:(tabId:string)=>provider.clearTabQuarantine!(tabId)}:{}),
      ...(provider.beginTabRecovery?{beginTabRecovery:(tabId:string)=>provider.beginTabRecovery!(tabId)}:{}),
      ...(provider.completeTabRecovery?{completeTabRecovery:(tabId:string)=>provider.completeTabRecovery!(tabId)}:{}),
      ...(provider.failTabRecovery?{failTabRecovery:(tabId:string)=>provider.failTabRecovery!(tabId)}:{}),
      ...(provider.getRunOutputDir?{getRunOutputDir:(runId:string)=>provider.getRunOutputDir!(runId)}:{}),
    };
    this.builtinMcp.register(adapted);
  }
  get active():ActiveRun|undefined{return this.actives.values().next().value;}
  get activeRuns():ActiveRun[]{return [...this.actives.values()];}
  ownerOf(tabId:string):ActiveRun|undefined{const owner=this.owners.get(tabId);return owner?this.actives.get(owner):undefined;}
  get permission():PendingPermission|undefined{return this.permissions[0];}
  permissionFor(tabId?:string,chatId?:string):PendingPermission|undefined{return this.permissions.find(p=>(chatId&&p.chatId===chatId)||(tabId&&p.tabId===tabId));}
  pendingPermissions(){return this.permissions.map(({id,runId,tabId,chatId,scope,detail,critical})=>({id,runId,tabId,chatId,scope,detail,critical:Boolean(critical)}));}
  register(args:any){
    if(typeof args.runId!=='string'||typeof args.chatId!=='string'||typeof args.tabId!=='string')throw new Error('无效任务注册');
    if(this.actives.has(args.runId))throw new Error('任务已注册');
    for(const existing of this.actives.values()){
      if(args.tabId&&existing.target.tabId===args.tabId)throw new Error('当前标签页已有任务正在执行');
      if(args.chatId&&existing.chatId===args.chatId)throw new Error('当前对话已有任务正在执行');
    }
    this.tabs.get(args.tabId);
    this.claimTab(args.runId,args.tabId);
    const sharedTabGrants=new Map<string,string>();
    if(Array.isArray(args.sharedTabGrants)){
      for(const item of args.sharedTabGrants){
        if(sharedTabGrants.size>=MAX_SHARED_TABS)break;
        const id=typeof item?.id==='string'?item.id:'';
        const grantedOrigin=typeof item?.grantedOrigin==='string'?item.grantedOrigin:'';
        if(!id||!grantedOrigin||id===args.tabId)continue;
        const tab=this.tabs.items.find(t=>t.id===id&&!t.hidden);
        if(!tab)continue;
        const liveUrl=tab.view?.webContents?.getURL?.()||tab.url||'';
        if(sanitizeOrigin(liveUrl)===grantedOrigin)sharedTabGrants.set(id,grantedOrigin);
      }
    }
    const profileId=typeof args.profileId==='string'?args.profileId:'';
    this.actives.set(args.runId,{
      runId:args.runId,
      chatId:args.chatId,
      profileId,
      initialTabId:args.tabId,
      target:{tabId:args.tabId},
      workTabId:undefined,
      agentTabs:new Set(),
      browserOpGrants:new Map(),
      webResponses:new Map(),
      originNetworkErrors:new Map(),
      workerControllers:new Map(),
      sharedTabGrants,
      revokedSharedTabs:new Set(),
      controller:new AbortController(),
    });return true;
  }
  private webTargetKey(raw:string,profileId=''){
    const url=new URL(raw);
    return ['http:','https:'].includes(url.protocol)?`${profileId}|${url.host}${url.pathname}${url.search}`:undefined;
  }
  private webOriginKey(raw:string,profileId=''){
    try{
      const url=new URL(raw);
      return ['http:','https:'].includes(url.protocol)?`${profileId}|${url.origin}`:undefined;
    }catch{return undefined;}
  }
  private webPolicy(active:ActiveRun){
    const profileId=active.profileId||'';
    const HARD_NET_ERR_RE=/ERR_TUNNEL_CONNECTION_FAILED|ERR_PROXY_CONNECTION_FAILED|ERR_NAME_NOT_RESOLVED|ERR_CONNECTION_REFUSED|ERR_CONNECTION_TIMED_OUT|ERR_ADDRESS_UNREACHABLE|ENOTFOUND|ECONNREFUSED|EAI_AGAIN/i;
    return {
      assertWebTarget:(raw:string)=>{
        const key=this.webTargetKey(raw,profileId);
        if(!key)return;
        const preference=active.sourcePreference;
        if(preference?.mode==='only'&&!matchesResearchSource(raw,preference.sources)){
          throw Object.assign(new Error('网页超出用户确认的来源范围'),{code:'WEB_SOURCE_OUT_OF_SCOPE',executed:false});
        }
        const originKey=this.webOriginKey(raw,profileId);
        const netErr=originKey?active.originNetworkErrors.get(originKey):undefined;
        if(netErr&&netErr.count>=2){
          const origin=new URL(raw).origin;
          throw Object.assign(
            new Error(`目标站点 ${origin} 在当前网络环境下已连续 ${netErr.count} 次连接失败（${netErr.code}），已停止重复尝试`),
            {code:'WEB_ORIGIN_UNREACHABLE',executed:false},
          );
        }
        const state=active.webResponses.get(key);
        if(state?.status===401||state?.status===403){
          throw Object.assign(new Error(`此任务已收到 HTTP ${state.status}，请使用其他授权来源`),{code:'WEB_TARGET_BLOCKED',executed:false});
        }
        if((state?.status===429||state?.status===503)&&(state.retryAt??0)>Date.now()){
          const remainingMs=Math.max(0,(state.retryAt??0)-Date.now());
          throw Object.assign(new Error('目标站点要求等待后再读取'),{code:'WEB_TARGET_RATE_LIMITED',retryAfterMs:remainingMs,executed:false});
        }
        if(state&&(state.attempts??0)>=3&&state.status>=400&&state.retryable){
          throw Object.assign(new Error(`目标地址已连续失败 ${state.attempts} 次（HTTP ${state.status}），已停止重试`),{code:'WEB_TARGET_RETRY_EXHAUSTED',executed:false});
        }
      },
      recordWebSuccess:(raw:string)=>{
        const originKey=this.webOriginKey(raw,profileId);
        if(originKey)active.originNetworkErrors.delete(originKey);
      },
      recordWebNetworkError:(raw:string,code:string,message:string)=>{
        const match=HARD_NET_ERR_RE.exec(code)||HARD_NET_ERR_RE.exec(message);
        if(!match)return;
        const originKey=this.webOriginKey(raw,profileId);
        if(!originKey)return;
        const prev=active.originNetworkErrors.get(originKey);
        active.originNetworkErrors.set(originKey,{
          count:(prev?.count??0)+1,
          code:match[0].toUpperCase(),
          lastError:message.slice(0,200),
        });
      },
      recordWebResponse:(requested:string,actual:string,status:number,retryAfterMs?:number,headers?:Headers)=>{
        const classified=classifyHttpResponse(status,headers);
        if(status<400){
          for(const raw of [requested,actual]){
            const originKey=this.webOriginKey(raw,profileId);
            if(originKey)active.originNetworkErrors.delete(originKey);
          }
          return;
        }
        const effectiveRetryAfter=retryAfterMs??classified.retryAfterMs;
        for(const raw of [requested,actual]){
          const key=this.webTargetKey(raw,profileId);
          if(!key)continue;
          const prev=active.webResponses.get(key);
          const attempts=(prev?.attempts??0)+1;
          const retryAt=(status===429||status===503)
            ?Date.now()+(effectiveRetryAfter??(status===429?30_000:5_000))
            :undefined;
          active.webResponses.set(key,{
            status,
            requestStatus:classified.requestStatus,
            contentStatus:classified.contentStatus,
            retryable:classified.retryable,
            ...(effectiveRetryAfter!==undefined?{retryAfterMs:effectiveRetryAfter}:{}),
            ...(retryAt!==undefined?{retryAt}:{}),
            attempts,
            ...(classified.failureReason?{blockedReason:classified.failureReason}:{}),
          });
        }
      },
    };
  }
  private claimTab(runId:string,tabId:string){
    if(typeof tabId!=='string'||!tabId)throw new Error('无效标签页');
    this.tabs.get(tabId);
    const owner=this.owners.get(tabId);
    if(owner&&owner!==runId)throw new Error('标签页已由其他任务占用');
    this.owners.set(tabId,runId);
  }
  private pruneSharedGrants(active:ActiveRun){
    for(const [id,grantedOrigin] of [...active.sharedTabGrants.entries()]){
      const tab=this.tabs.items.find(t=>t.id===id&&!t.hidden);
      const liveUrl=tab?.view?.webContents?.getURL?.()||tab?.url||'';
      if(!tab||sanitizeOrigin(liveUrl)!==grantedOrigin){
        active.sharedTabGrants.delete(id);
        active.revokedSharedTabs.add(id);
      }
    }
  }
  private classifyTabAccess(active:ActiveRun,tabId:string):'agent'|'initial'|'shared_readonly'|'revoked'|'denied'{
    if(!tabId||typeof tabId!=='string')return 'denied';
    this.pruneSharedGrants(active);
    if(active.agentTabs.has(tabId))return 'agent';
    if(tabId===active.initialTabId)return 'initial';
    if(active.revokedSharedTabs.has(tabId))return 'revoked';
    if(active.sharedTabGrants.has(tabId))return 'shared_readonly';
    if(tabId===active.target.tabId)return 'agent';
    return 'denied';
  }
  private isTabAllowed(active:ActiveRun,tabId:string){
    const role=this.classifyTabAccess(active,tabId);
    return role==='agent'||role==='initial'||role==='shared_readonly';
  }
  private assertSharedTabAccess(active:ActiveRun,tabId:string){
    if(!tabId||typeof tabId!=='string')throw new Error('无效标签页 ID');
    const role=this.classifyTabAccess(active,tabId);
    if(role==='agent'||role==='initial')return;
    if(role==='shared_readonly'){
      const owner=this.owners.get(tabId);
      if(owner&&owner!==active.runId)throw new Error('标签页已由其他任务占用');
      return;
    }
    throw new Error('共享标签页未授权，或因页面跳转/关闭已自动失效');
  }
  private liveTabContext(activeTabId:string,active?:ActiveRun){
    if(active)this.pruneSharedGrants(active);
    const raw=typeof (this.tabs as any)?.state==='function'?(this.tabs as any).state():undefined;
    if(!Array.isArray(raw))return undefined;
    const grants:SharedTabGrant[]=active?[...active.sharedTabGrants.entries()].map(([id,grantedOrigin])=>({id,grantedOrigin})):[];
    const target=active?.agentTabs.has(activeTabId)?this.tabs.items?.find(tab=>tab.id===activeTabId):undefined;
    if(target&&!raw.some(tab=>tab.id===activeTabId)){
      raw.push({id:target.id,url:target.view.webContents.getURL()||target.url,title:target.title});
    }
    return buildTabContext(raw,activeTabId,grants);
  }
  private resolveRootRunId(runId:string){const idx=runId.indexOf(':worker:');return idx>=0?runId.slice(0,idx):runId;}
  private get(runId:string){const found=this.actives.get(runId)??this.actives.get(this.resolveRootRunId(runId));if(!found)throw new Error('任务已失效');return found;}
  private async withTabLock<T>(tabId:string,fn:()=>Promise<T>):Promise<T>{
    const prev=this.tabLocks.get(tabId);
    let release!:()=>void;
    const gate=new Promise<void>(r=>{release=r;});
    const next=(prev??Promise.resolve()).then(()=>gate,()=>gate);
    this.tabLocks.set(tabId,next);
    if(prev)await prev;
    try{return await fn();}
    finally{release();if(this.tabLocks.get(tabId)===next)this.tabLocks.delete(tabId);}
  }
  private signalFor(active:ActiveRun,runId:string):AbortSignal{
    if(runId===active.runId)return active.controller.signal;
    if(!active.workerControllers)active.workerControllers=new Map();
    let wc=active.workerControllers.get(runId);
    if(!wc){
      wc=new AbortController();
      if(active.controller.signal.aborted){
        wc.abort();
      }else{
        const onParentAbort=()=>wc!.abort();
        active.controller.signal.addEventListener('abort',onParentAbort,{once:true});
      }
      active.workerControllers.set(runId,wc);
    }
    return wc.signal;
  }
  cancel(runId:string){
    const active=this.get(runId);
    if(runId!==active.runId&&runId.startsWith(active.runId+':worker:')){
      const wc=active.workerControllers?.get(runId);
      if(wc&&!wc.signal.aborted)wc.abort();
      this.closeWorkerWorkTab(active,runId);
      for(const p of [...this.permissions])if(p.runId===runId)p.resolve('deny');
      return true;
    }
    if(active.controller.signal.aborted)return true;
    active.controller.abort();
    active.browserOpGrants.clear();
    active.webResponses.clear();
    active.originNetworkErrors.clear();
    for(const wc of active.workerControllers?.values()??[])if(!wc.signal.aborted)wc.abort();
    if(active.agentTabs.has(active.target.tabId))active.target.tabId=active.initialTabId;
    for(const workerId of active.workerWorkTabs?.keys()??[])this.closeWorkerWorkTab(active,workerId);
    for(const tabId of active.agentTabs){
      const tab=this.tabs.items?.find(item=>item.id===tabId);
      if(tab?.hidden||(tab?.transient&&!active.handedOffTabs?.has(tabId)&&tab.agentWork!==false))this.tabs.close(tabId);
    }
    const prefix=runId+':worker:';
    for(const p of [...this.permissions])if(p.runId===runId||p.runId.startsWith(prefix))p.resolve('deny');
    return true;
  }
  private closeWorkerWorkTab(active:ActiveRun,workerId:string){
    const wc=active.workerControllers?.get(workerId);
    if(wc&&!wc.signal.aborted)wc.abort();
    active.workerControllers?.delete(workerId);
    const workId=active.workerWorkTabs?.get(workerId);
    if(workId){
      active.workerWorkTabs?.delete(workerId);
      const work=this.tabs.items.find(tab=>tab.id===workId);
      if(work?.hidden){
        active.agentTabs.delete(workId);
        if(this.owners.get(workId)===active.runId)this.owners.delete(workId);
        this.browserProvider?.invalidateTab?.(workId,{clearQuarantine:true});
        this.tabs.close(workId);
      }
      void this.releaseRunResources(workerId);
    }
  }
  private releaseRunResources(runId:string):Promise<void>{
    return Promise.all([
      this.builtinMcp.releaseRun(runId),
      this.resources.releaseRunTemp(runId).catch(()=>{}),
    ]).then(()=>{});
  }
  finish(runId:string){
    const active=this.actives.get(runId);
    if(!active&&runId.includes(':worker:')){
      const parent=this.actives.get(this.resolveRootRunId(runId));
      if(parent)this.closeWorkerWorkTab(parent,runId);
    }
    if(active){
      const workerIds=new Set([...(active.workerWorkTabs?.keys()??[])]);
      this.cancel(runId);
      this.actives.delete(runId);
      for(const [tabId,owner] of this.owners)if(owner===runId)this.owners.delete(tabId);
      const prefix=runId+':worker:';
      this.permissions=this.permissions.filter(p=>p.runId!==runId&&!p.runId.startsWith(prefix));
      for(const workerId of workerIds){
        void this.releaseRunResources(workerId);
      }
      void this.releaseRunResources(runId);
      this.changed();
    }
    return true;
  }
  reset(){
    for(const runId of [...this.actives.keys()])this.finish(runId);
    this.grants.clear();this.permissions=[];this.tabLocks.clear();
    this.tools=new BrowserTools(this.tabs);this.changed();
  }
  forget(tabId:string){
    this.browserProvider?.invalidateTab?.(tabId);
    for(const active of this.actives.values()){
      for(const [key,grant] of active.browserOpGrants.entries()){
        if(grant.tabId===tabId)active.browserOpGrants.delete(key);
      }
    }
  }
  revokeMcp(id:string){
    for(const grants of this.grants.values()){
      grants.delete('mcp:'+id);
      for(const scope of grants)if(scope.startsWith(effectScopePrefix(id))||toolScopeServer(scope)===id)grants.delete(scope);
    }
    for(const active of this.actives.values()){
      if(active.effectTicket?.server===id)delete active.effectTicket;
    }
    for(const p of [...this.permissions]){
      if(p.scope==='mcp:'+id||p.scope.startsWith(effectScopePrefix(id))||toolScopeServer(p.scope)===id)p.resolve('deny');
    }
  }
  answer(id:string,choice:string){
    const perm=this.permissions.find(p=>p.id===id);
    if(!perm)throw new Error('授权请求已失效');
    if(!['once','session','deny'].includes(choice))throw new Error('无效授权');
    perm.resolve(choice);return true;
  }
  grantPending(){for(const p of [...this.permissions])if(!p.critical)p.resolve('once');}
  private async authorizeBrowserOperation(
    runId:string,
    scope:BrowserOperationScope,
    detail:string,
    tabId?:string,
  ):Promise<boolean>{
    const active=this.get(runId),signal=this.signalFor(active,runId);
    signal.throwIfAborted();
    this.assertBrowserAvailable(active);
    const boundTabId=typeof tabId==='string'&&tabId.trim()?tabId.trim():(active.target.tabId||'');
    let existingTab:ReturnType<Tabs['get']>|undefined;
    if(boundTabId){
      if(!this.isTabAllowed(active,boundTabId)){
        throw browserExecutionError('TAB_ACCESS_DENIED','目标标签页未授权或不存在','not_started');
      }
      try{existingTab=this.tabs.get(boundTabId);}catch{existingTab=undefined;}
      if(!existingTab||existingTab.view?.webContents?.isDestroyed?.()){
        throw browserExecutionError('TAB_CLOSED','目标标签页已关闭或不可用','not_started');
      }
    }else if(scope!=='tabs'){
      throw browserExecutionError('NO_ACTIVE_TAB','当前任务没有可操作的已授权标签页','not_started');
    }
    const profileId=active.profileId||'';
    const expectedRevision=existingTab&&typeof existingTab.revision==='number'?existingTab.revision:0;
    const expectedUrl=existingTab?(existingTab.view?.webContents?.getURL?.()||existingTab.url||''):'';
    const expectedOrigin=/^https?:/.test(expectedUrl)?new URL(expectedUrl).origin:'';
    const grantKey=`${scope}:${profileId}:${boundTabId}`;
    const existingGrant=active.browserOpGrants.get(grantKey);
    if(existingGrant&&existingGrant.profileId===profileId&&existingGrant.tabId===boundTabId){
      return true;
    }
    if(this.isFullAccess()){
      active.browserOpGrants.set(grantKey,{scope,profileId,tabId:boundTabId,grantedAt:Date.now()});
      return true;
    }
    if(this.permissions.some(p=>p.runId===runId))throw new Error('已有待确认操作');
    this.waiting(runId,true);
    const id=randomUUID();
    const scopeLabel=scope==='navigate'?'页面导航':scope==='tabs'?'标签页管理':'页面交互操作';
    const promptDetail=`本轮浏览器操作确认（${scopeLabel}）\n${detail}`;
    try{
      const choice=await new Promise<string>(resolve=>{
        const abort=()=>resolve('deny');
        signal.addEventListener('abort',abort,{once:true});
        this.permissions.push({
          id,
          runId,
          tabId:boundTabId,
          chatId:active.chatId,
          scope:`browser-op:${scope}`,
          detail:promptDetail,
          critical:false,
          resolve:value=>{signal.removeEventListener('abort',abort);resolve(value);},
        });
        this.changed();
      });
      signal.throwIfAborted();
      this.assertBrowserAvailable(active);
      if(choice==='deny'){
        throw browserExecutionError('BROWSER_OP_AUTH_DENIED','用户拒绝本轮浏览器操作授权','not_started');
      }
      if((active.profileId||'')!==profileId){
        throw browserExecutionError('STALE_PROFILE_CONTEXT','授权期间身份上下文已变化，已取消操作','not_started');
      }
      if(boundTabId){
        let liveTab:ReturnType<Tabs['get']>|undefined;
        try{liveTab=this.tabs.get(boundTabId);}catch{liveTab=undefined;}
        if(!liveTab||liveTab.view?.webContents?.isDestroyed?.()){
          throw browserExecutionError('TAB_CLOSED','授权期间目标标签页已关闭，已取消操作','not_started');
        }
        if(typeof liveTab.revision==='number'&&liveTab.revision!==expectedRevision){
          throw browserExecutionError('STALE_PAGE_REVISION','授权后目标页面已导航变化，已取消执行','not_started');
        }
        const currentUrl=liveTab.view?.webContents?.getURL?.()||liveTab.url||'';
        const currentOrigin=/^https?:/.test(currentUrl)?new URL(currentUrl).origin:'';
        if(expectedOrigin&&currentOrigin&&currentOrigin!==expectedOrigin){
          throw browserExecutionError('STALE_PAGE_ORIGIN','授权后目标页面来源已变化，已取消执行','not_started');
        }
      }
      active.browserOpGrants.set(grantKey,{scope,profileId,tabId:boundTabId,grantedAt:Date.now()});
      return true;
    }finally{
      this.permissions=this.permissions.filter(p=>p.id!==id);
      this.waiting(runId,false);
      this.changed();
    }
  }
  private async authorize(runId:string,scope:string,detail:string,options?:{critical?:boolean}){
    const active=this.get(runId),signal=this.signalFor(active,runId);signal.throwIfAborted();
    this.assertBrowserAvailable(active);
    const critical=Boolean(options?.critical);
    if(!critical&&this.isFullAccess())return true;
    if(!critical&&this.grants.get(active.chatId)?.has(scope))return true;
    if(this.permissions.some(p=>p.runId===runId))throw new Error('已有待确认操作');
    this.waiting(runId,true);
    const id=randomUUID();
    try{
      const choice=await new Promise<string>(resolve=>{
        const abort=()=>resolve('deny');signal.addEventListener('abort',abort,{once:true});
        this.permissions.push({id,runId,tabId:active.target.tabId,chatId:active.chatId,scope,detail,critical,resolve:value=>{signal.removeEventListener('abort',abort);resolve(value);}});
        this.changed();
      });
      signal.throwIfAborted();
      if(choice==='deny')throw Object.assign(new Error('用户拒绝此次操作'),{code:'WEB_AUTH_DENIED'});
      if(choice==='session'&&!critical){if(!this.grants.has(active.chatId))this.grants.set(active.chatId,new Set());this.grants.get(active.chatId)!.add(scope);}
      return true;
    }finally{
      this.permissions=this.permissions.filter(p=>p.id!==id);
      this.waiting(runId,false);
      this.changed();
    }
  }
  private effect(server:unknown,tool:unknown):PngToolEffect{
    if(typeof server!=='string'||typeof tool!=='string'||!this.mcpEnabled(server))throw new Error('MCP 服务未启用');
    const effects=this.packages.find(pkg=>pkg.id===server)?.service.effects;
    if(!effects||!Object.hasOwn(effects,tool))throw new Error('工具未注册桌面操作');
    return effects[tool];
  }
  private assertBrowserAvailable(active:ActiveRun){
    if(active.handoffPending)throw Object.assign(new Error('已暂停网页操作，等待用户归还控制权'),{code:'HANDOFF_PENDING'});
  }

  private async handoff(active:ActiveRun,resume:boolean,tabId?:string){
    if(!resume){
      active.handoffPending=true;
      active.browserOpGrants.clear();
      delete active.effectTicket;
      for(const permission of this.permissions)if(permission.runId===active.runId)permission.resolve('deny');
      this.changed();
    }
    try{
      return await this.withTabLock('run:'+active.runId,async()=>{
        const signal=active.controller.signal;
        signal.throwIfAborted();
        const tab=active.handoffTab??this.tabs.items.find(item=>item.id===(tabId||active.target.tabId));
        if(!tab||!this.tabs.items.includes(tab)||this.owners.get(tab.id)!==active.runId||(resume&&!active.handoffTab)||(tabId&&tabId!==tab.id)){
          throw Object.assign(new Error('接管标签页已关闭或已不属于当前任务'),{code:'HANDOFF_TAB_UNAVAILABLE'});
        }
        if(!resume&&!active.handoffTab){
          if(tab.hidden){
            tab.chatId=active.chatId;
            tab.sideOpen=this.tabs.items.find(item=>item.id===active.initialTabId)?.sideOpen;
            this.tabs.publishBackground(tab.id);
          }
          active.target.tabId=tab.id;
          active.handoffTab=tab;
          active.browserVisibleActive=true;
          (active.handedOffTabs??=new Set()).add(tab.id);
          this.changed();
        }
        const wc=tab.view?.webContents;
        const currentUrl=handoffPageUrl(wc?.getURL?.()||tab.url||'');
        let currentOrigin='';
        if(currentUrl)currentOrigin=new URL(currentUrl).origin;
        if(!resume)return {tabId:tab.id,currentUrl,currentOrigin,title:tab.title||'',revision:tab.revision};
        this.browserProvider?.beginTabRecovery?.(tab.id);
        try{
          this.browserProvider?.invalidateTab?.(tab.id);
          if(!this.tabs.items.includes(tab)||wc.isDestroyed?.()||this.owners.get(tab.id)!==active.runId){
            this.browserProvider?.invalidateTab?.(tab.id,{clearQuarantine:true});
            throw Object.assign(new Error('接管标签页已关闭或已不属于当前任务'),{code:'HANDOFF_TAB_UNAVAILABLE'});
          }
          if(this.browserProvider?.completeTabRecovery){
            this.browserProvider.completeTabRecovery(tab.id);
          }else{
            this.browserProvider?.clearTabQuarantine?.(tab.id);
          }
          return {tabId:tab.id,currentUrl,currentOrigin,title:tab.title||'',revision:tab.revision};
        }catch(error){
          if(this.tabs.items.includes(tab)&&!wc.isDestroyed?.()){
            this.browserProvider?.failTabRecovery?.(tab.id);
          }
          throw error;
        }
      });
    }finally{
      if(resume||!active.handoffTab){
        active.handoffPending=false;
        delete active.handoffTab;
        this.changed();
      }
    }
  }

  execute(method:string,args:any):Promise<any>{
    return this.executeInner(method,args).catch(error=>{
      if(method==='browser.run'&&args?.name==='browser_evaluate'&&error?.executionStarted===undefined){
        throw browserExecutionError(typeof error?.code==='string'?error.code:'EVAL_NOT_STARTED',error instanceof Error?error.message:String(error),'not_started');
      }
      throw error;
    });
  }

  private async executeInner(method:string,args:any):Promise<any>{
    if(method==='run.register')return this.register(args);
    if(method==='run.cancel')return this.cancel(args.runId);
    if(method==='run.end')return this.finish(args.runId);
    if(method==='browser.listTools'){
      if(!this.builtinMcp.get('playwright'))return {tools:[]};
      return {tools:await this.builtinMcp.listTools('playwright')};
    }
    const active=this.get(args.runId);active.controller.signal.throwIfAborted();
    if(method==='run.handoff.pending'||method==='browser.handoff_state')return this.handoff(active,method==='browser.handoff_state',args.tabId);
    if(WORKSPACE_HOST_METHODS.has(method)){
      return handleWorkspaceHostMethod(
        {
          images:this.images,
          toolResults:this.toolResults,
          artifacts:this.artifacts,
          resources:this.resources,
          sandbox:this.sandbox,
          authorize:(runId,scope,detail,options)=>this.authorize(runId,scope,detail,options),
        },
        active,
        method,
        args,
      );
    }
    if(method==='browser.authorizeOperation'){
      const scope=args?.scope;
      if(scope!=='navigate'&&scope!=='interact'&&scope!=='tabs'){
        throw browserExecutionError('INVALID_ARGUMENT','无效的浏览器操作授权范围','not_started');
      }
      const detail=String(args?.detail??`请求启用 ${scope} 浏览器操作权限`).slice(0,4000);
      const tabId=typeof args?.tabId==='string'&&args.tabId.trim()?args.tabId.trim():active.target.tabId;
      await this.authorizeBrowserOperation(args.runId,scope,detail,tabId);
      return {authorized:true,scope,tabId,profileId:active.profileId||''};
    }
    if(BROWSER_HOST_METHODS.has(method)){
      return handleBrowserHostMethod(
        {
          tabs:this.tabs,
          tools:this.tools,
          builtinMcp:this.builtinMcp,
          images:this.images,
          artifacts:this.artifacts,
          resources:this.resources,
          get:runId=>this.get(runId),
          assertBrowserAvailable:runActive=>this.assertBrowserAvailable(runActive),
          withTabLock:(key,fn)=>this.withTabLock(key,fn),
          authorize:(runId,scope,detail,options)=>this.authorize(runId,scope,detail,options),
          authorizeBrowserOperation:(runId,scope,detail,tabId)=>this.authorizeBrowserOperation(runId,scope,detail,tabId),
          webPolicy:runActive=>this.webPolicy(runActive),
          claimTab:(runId,tabId)=>this.claimTab(runId,tabId),
          releaseOwnerIfMatch:(tabId,runId)=>{if(this.owners.get(tabId)===runId)this.owners.delete(tabId);},
          pruneSharedGrants:runActive=>this.pruneSharedGrants(runActive),
          assertSharedTabAccess:(runActive,tabId)=>this.assertSharedTabAccess(runActive,tabId),
          isTabAllowed:(runActive,tabId)=>this.isTabAllowed(runActive,tabId),
          liveTabContext:(tabId,runActive)=>this.liveTabContext(tabId,runActive),
          signalFor:(runActive,runId)=>this.signalFor(runActive,runId),
          changed:()=>this.changed(),
        },
        active,
        method,
        args,
      );
    }
    if(method==='authorization.request'){
      if(typeof args.scope!=='string')throw new Error('无效授权范围');
      if(args.scope.startsWith('mcp-tool:')){
        let identity:any;try{identity=JSON.parse(args.scope.slice(9));}catch{throw new Error('无效工具授权');}
        if(!Array.isArray(identity)||identity.length!==2||identity.some(v=>typeof v!=='string'||!v)||identity[0]!==args.server||identity[1]!==args.tool||!this.mcpEnabled(identity[0]))throw new Error('MCP 服务未启用或工具授权无效');
      }else if(!args.scope.startsWith('mcp:')||!this.mcpEnabled(args.scope.slice(4)))throw new Error('MCP 服务未启用');
      return this.authorize(args.runId,args.scope,String(args.detail??'').slice(0,4000));
    }
    if(method==='mcp.effect.prepare'||method==='mcp.effect.complete'){
      const {server,tool}=args,effect=this.effect(server,tool);
      if(method==='mcp.effect.prepare'){
        if(!args.input||typeof args.input!=='object'||Array.isArray(args.input))throw new Error('无效工具参数');
        const requestedSaveTo=(args.input as Record<string,unknown>).saveTo;
        const saveTo=resolveEffectSaveTarget(
          requestedSaveTo,
          effect.defaultSaveTo,
          Boolean(this.resources),
          Boolean(this.downloads),
        );
        delete active.effectTicket;
        const detail=effect.prepare(args.input).slice(0,4000);
        const destLine=saveTo==='resource'
          ?'\n保存到受控任务资源区（随任务生命周期自动管理）'
          :'\n保存到 '+this.downloads!.directory();
        await this.authorize(args.runId,effectScopePrefix(server)+tool,detail+destLine);
        this.get(args.runId).controller.signal.throwIfAborted();
        const id=randomUUID();
        const operationId=typeof args.operationId==='string'&&args.operationId.trim()?args.operationId.trim():randomUUID();
        const binding=createHash('sha256').update(JSON.stringify([active.profileId,active.chatId,server,tool,saveTo,
          saveTo==='downloads'?path.resolve(this.downloads!.directory()):null])).digest('hex');
        if(this.journalInvalid||Object.values(this.effectJournal.get(operationId)??{}).some(e=>e.binding!==binding)){
          throw new EffectUncertainError('Effect journal invalid or operation scope mismatch');
        }
        active.effectTicket={id,runId:args.runId,server,tool,saveTo,operationId,binding};
        return id;
      }
      const ticket=active.effectTicket;
      if(!ticket||ticket.id!==args.ticket||ticket.runId!==args.runId||ticket.server!==server||ticket.tool!==tool)throw new Error('工具操作尚未授权或授权已失效');
      delete active.effectTicket;
      const transfer=effect.transfer(args.result);
      if(transfer.saveTo!==undefined&&transfer.saveTo!==ticket.saveTo){
        throw new Error(`工具返回的保存目标（${transfer.saveTo}）与授权票据（${ticket.saveTo}）冲突，已拒绝落盘`);
      }
      const useResource=ticket.saveTo==='resource';
      if(useResource&&!this.resources)throw new Error('授权后受控任务资源区不可用，已拒绝落盘');
      if(!useResource&&!this.downloads)throw new Error('授权后桌面下载能力不可用，已拒绝落盘');
      const isBatch='items' in transfer&&Array.isArray(transfer.items);
      const items:PngTransferItem[]=isBatch?transfer.items:[transfer as PngTransferItem];
      if(items.length===0)throw new Error('工具没有返回可保存的导出条目');

      // Preflight validate all inputs and targets before writing any item.
      for(const item of items){
        if(!item||typeof item!=='object'||typeof item.url!=='string'||!item.url.trim()||typeof item.filename!=='string'||!item.filename.trim()){
          throw new Error('导出条目缺少有效的下载地址或文件名，已拒绝落盘');
        }
        const itemSaveTo=(item as unknown as {saveTo?:unknown}).saveTo;
        if(itemSaveTo!==undefined&&itemSaveTo!==ticket.saveTo){
          throw new Error(`导出条目的保存目标（${String(itemSaveTo)}）与授权票据（${ticket.saveTo}）冲突，已拒绝落盘`);
        }
      }

      const operationId=ticket.operationId;
      const saveOne=async(item:PngTransferItem,index:number)=>{
        const sourceKey=item.sourceKey||`mcp-png:${server}:${item.filename}`;
        const itemId='item_'+createHash('sha256').update(JSON.stringify([operationId,sourceKey,item.filename,items.slice(0,index).filter(prev=>prev.filename===item.filename&&(prev.sourceKey||`mcp-png:${server}:${prev.filename}`)===sourceKey).length])).digest('hex').slice(0,16);
        const existing=this.getJournalItem(operationId,itemId);
        if(existing && (existing.binding!==ticket.binding||existing.status==='uncertain')){
          throw new EffectUncertainError('Operation requires verification');
        }
        if(existing?.status==='confirmed'&&existing.receipt!==undefined){
          return existing.receipt;
        }
        const resolvedPurpose=item.purpose||'asset';
        const resolvedIsRef=item.isReference===true;

        // Reconcile pending entry if file was written before a crash lost the receipt.
        if(existing?.status==='pending'){
          if(!useResource&&existing.expectedTarget&&existsSync(existing.expectedTarget)){
            let diskDigest:string|undefined;
            try{diskDigest=createHash('sha256').update(readFileSync(existing.expectedTarget)).digest('hex');}
            catch{/* An unreadable target must go through the same review as a mismatch. */}
            if(existing.expectedDigest&&diskDigest===existing.expectedDigest){
              const recovered={
                filename:path.basename(existing.expectedTarget),
                path:existing.expectedTarget,
                ...(item.nodeId?{nodeId:item.nodeId}:{}),
                ...(item.origin?{origin:item.origin}:{}),
                ...(item.transform?{transform:item.transform}:{}),
                purpose:resolvedPurpose,
                isReference:resolvedIsRef,
                saveTo:'downloads' as const,
                itemId,
                operationId,
                recoveredFromReceiptCheck:true,
              };
              this.setJournalItem(operationId,{...existing,status:'confirmed',receipt:recovered});
              return recovered;
            }
            this.setJournalItem(operationId,{...existing,status:'uncertain',reason:'unverified_existing_target'});
            throw new EffectUncertainError(`目标文件已存在但回执缺失且摘要无法核验（${item.filename}），请转入不确定操作复核`);
          }
          if(useResource&&existing.expectedDigest&&this.resources){
            const list=await this.resources.list({profileId:active.profileId??'',chatId:active.chatId,runId:args.runId});
            const match=list.find(d=>d.sourceKey===sourceKey&&d.digest===existing.expectedDigest);
            if(match){
              const recovered={
                resourceId:match.resourceId,
                imageId:match.resourceId,
                version:match.version,
                filename:match.name,
                path:match.storageRef,
                mimeType:match.mimeType,
                sizeBytes:match.sizeBytes,
                ...(item.nodeId?{nodeId:item.nodeId}:{}),
                ...(item.origin?{origin:item.origin}:{}),
                ...(item.transform?{transform:item.transform}:{}),
                purpose:resolvedPurpose,
                isReference:resolvedIsRef,
                saveTo:'resource' as const,
                itemId,
                operationId,
                recoveredFromReceiptCheck:true,
              };
              this.setJournalItem(operationId,{...existing,status:'confirmed',receipt:recovered});
              return recovered;
            }
            if(list.some(d=>d.sourceKey===sourceKey)||list.length>=50){
              this.setJournalItem(operationId,{...existing,status:'uncertain',reason:'unverified_resource'});
              throw new EffectUncertainError('Resource requires verification');
            }
          }
        }

        if(useResource&&this.resources){
          const fetcher=this.downloads?.fetchBytes
            ?this.downloads.fetchBytes(item.url,item.filename,active.controller.signal)
            :fetchValidatedPngBytes(item.url,item.filename,active.controller.signal);
          const pngBytes=await fetcher;
          const expectedDigest=createHash('sha256').update(pngBytes).digest('hex');
          this.setJournalItem(operationId,{
            binding:ticket.binding,
            itemId,
            saveTo:'resource',
            filename:item.filename,
            sourceKey,
            expectedDigest,
            status:'pending',
          });
          const desc=await this.resources.register(
            {profileId:active.profileId??'',chatId:active.chatId,runId:args.runId,parentRunId:args.runId!==active.runId?active.runId:undefined},
            {
              provider:'external_mcp',
              sourceKey,
              name:item.filename,
              mimeType:'image/png',
              capabilities:['read','preview','mount'],
              trustLevel:'unverified_external',
              hostSaved:true,
              contentVerified:true,
              origin:{provider:'external_mcp',server,...(item.origin??{})},
              content:pngBytes,
              holderKind:'run_temp',
              holderId:active.runId,
            },
          );
          const receipt={
            resourceId:desc.resourceId,
            imageId:desc.resourceId,
            version:desc.version,
            filename:desc.name,
            path:desc.storageRef,
            mimeType:'image/png',
            sizeBytes:desc.sizeBytes,
            ...(item.nodeId?{nodeId:item.nodeId}:{}),
            ...(item.origin?{origin:item.origin}:{}),
            ...(item.transform?{transform:item.transform}:{}),
            purpose:resolvedPurpose,
            isReference:resolvedIsRef,
            saveTo:'resource' as const,
            itemId,
            operationId,
            uploadHint:'已保存至受控任务资源区；如需传给页面 JS 上传（如 sdk.uploadImage(File)），请调用 browser_evaluate 并传 files=[{key, filename, source:{type:"imageRef", id: resourceId}}]；如需查看图像请调用 readImage(source:{type:"imageRef", id: resourceId})。',
          };
          this.setJournalItem(operationId,{
            binding:ticket.binding,
            itemId,
            saveTo:'resource',
            filename:item.filename,
            sourceKey,
            expectedTarget:desc.storageRef,
            expectedDigest,
            status:'confirmed',
            receipt,
          });
          return receipt;
        }
        let expectedTarget:string|undefined;
        let expectedDigest:string|undefined;
        const beforePublish=(target:string,digest:string)=>{
          this.setJournalItem(operationId,{
            binding:ticket.binding,itemId,saveTo:'downloads',filename:item.filename,sourceKey,
            expectedTarget:target,expectedDigest:digest,status:'pending',
          });
          expectedTarget=target;
          expectedDigest=digest;
        };
        this.setJournalItem(operationId,{
          binding:ticket.binding,itemId,saveTo:'downloads',filename:item.filename,sourceKey,status:'pending',
        });
        const saved=await this.downloads!.save(item.url,item.filename,active.controller.signal,beforePublish);
        let receipt:unknown=saved;
        if(saved&&typeof saved==='object'&&(item.origin||item.transform||isBatch||transfer.saveTo)){
          receipt={
            ...(saved as Record<string,unknown>),
            ...(item.nodeId?{nodeId:item.nodeId}:{}),
            ...(item.origin?{origin:item.origin}:{}),
            ...(item.transform?{transform:item.transform}:{}),
            purpose:resolvedPurpose,
            isReference:resolvedIsRef,
            saveTo:'downloads' as const,
            ...(isBatch?{itemId,operationId}:{}),
            uploadHint:'已保存为本地图片；如需传入页面 JS 上传（如 sdk.uploadImage(File)），可直接调用 browser_evaluate 并通过 files=[{key, source:{type:"file", path}}] 注入为浏览器 File 对象。',
          };
        }
        const savedPath=saved&&typeof saved==='object'&&typeof (saved as Record<string,unknown>).path==='string'
          ?(saved as Record<string,unknown>).path as string
          :expectedTarget;
        let finalDigest=expectedDigest;
        if(!finalDigest&&savedPath&&existsSync(savedPath)){
          try{finalDigest=createHash('sha256').update(readFileSync(savedPath)).digest('hex');}catch{/* ignore */}
        }
        this.setJournalItem(operationId,{
          binding:ticket.binding,
          itemId,
          saveTo:'downloads',
          filename:item.filename,
          sourceKey,
          expectedTarget:savedPath,
          ...(finalDigest?{expectedDigest:finalDigest}:{}),
          status:'confirmed',
          receipt,
        });
        return receipt;
      };

      if(!isBatch){
        try{return await saveOne(items[0],0);}
        catch(error){
          if(error instanceof EffectUncertainError)return {code:error.code,uncertain:true,error:error.message};
          throw error;
        }
      }
      // Bounded concurrency (max 4 in-flight downloads) for batch PNG exports; preserve succeeded items on partial failure.
      const results:Array<unknown|undefined>=new Array(items.length);
      const failedItems:Array<{index:number;filename:string;error:string;code?:string;uncertain?:boolean}>=[];
      let cursor=0;
      const workerCount=Math.min(4,items.length);
      await Promise.all(Array.from({length:workerCount},async()=>{
        while(cursor<items.length){
          const idx=cursor++;
          try{
            results[idx]=await saveOne(items[idx],idx);
          }catch(err){
            const msg=err instanceof Error?err.message:String(err);
            failedItems.push({
              index:idx,
              filename:items[idx].filename,
              error:msg,
              ...(err instanceof EffectUncertainError?{code:err.code,uncertain:true}:{}),
            });
          }
        }
      }));
      const succeededItems=results.filter(r=>r!==undefined);
      return {
        operationId,
        items:succeededItems,
        ...(failedItems.length>0?{failedItems:failedItems.sort((a,b)=>a.index-b.index),failedCount:failedItems.length}:{}),
        count:succeededItems.length,
        saveTo:ticket.saveTo,
        purpose:'asset',
        isReference:false,
        uploadHint:useResource
          ?'批量切图已保存至受控任务资源区；如需上传请调用 browser_evaluate 并通过 files=[{key, filename, source:{type:"imageRef", id: item.resourceId}}] 注入；如需查看图像请调用 readImage(source:{type:"imageRef", id: item.resourceId})。'
          :'批量切图已保存至下载目录；如需上传请调用 browser_evaluate 并通过 files=[{key, source:{type:"file", path: item.path}}] 注入。',
      };
    }
    throw new Error('不支持的桌面能力');
  }
}
