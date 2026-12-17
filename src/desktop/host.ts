import {randomUUID} from 'node:crypto';
import {open} from 'node:fs/promises';
import path from 'node:path';
import {BrowserTools,handoffPageUrl} from './browser-tools.js';
import {buildTabContext,MAX_SHARED_TABS,sanitizeOrigin,type SharedTabGrant} from './tabs.js';
import type {Tabs} from './tabs.js';
import {builtinPackages,type BuiltinSkillPackage,type PngToolEffect} from './builtin-packages.js';
import type {ChatImages} from './chat-images.js';
import type {ToolResults} from './tool-results.js';
import {MAX_ARTIFACT_BYTES,type ArtifactsStore} from './artifacts.js';
import {WorkspaceSandbox} from './workspace-exec.js';
import {evalError} from './browser-eval.js';
import {researchOrigin,researchUrl,matchesResearchSource} from './research-scope.js';

interface PngDownloads {
  directory():string;
  save(url:string,filename:string,signal:AbortSignal):Promise<unknown>;
}
interface EffectTicket {id:string;server:string;tool:string}
const effectScopePrefix=(server:string)=>'mcp-effect:'+encodeURIComponent(server)+':';
const researchTools=new Set(['browser_navigate','browser_read','browser_wait','browser_screenshot']);
const toolScopeServer=(scope:string)=>{
  if(!scope.startsWith('mcp-tool:'))return undefined;
  try{return JSON.parse(scope.slice(9))[0];}catch{return undefined;}
};

interface ActiveRun {
  runId:string;
  chatId:string;
  initialTabId:string;
  target:{tabId:string};
  workTabId?:string;
  agentTabs:Set<string>;
  webResponses:Map<string,{status:number;retryAt?:number}>;
  sourcePreference?:{mode:'prefer'|'only';sources:string[]};
  researchUrls?:ReadonlySet<string>;
  workerTabs?:Map<string,string>;
  researchOrigins?:ReadonlySet<string>;
  researchLocked?:boolean;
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
  private tools:BrowserTools;
  constructor(private tabs:Tabs,private changed:()=>void,private waiting:(runId:string,waiting:boolean)=>void,private mcpEnabled:(id:string)=>boolean,
    private downloads?:PngDownloads,private packages:readonly BuiltinSkillPackage[]=builtinPackages,private isFullAccess:()=>boolean=()=>false,private screenshotDirectory?:string,private images?:ChatImages,private toolResults?:ToolResults,private artifacts?:ArtifactsStore,readonly sandbox=new WorkspaceSandbox()){this.tools=new BrowserTools(tabs,screenshotDirectory);}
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
    this.actives.set(args.runId,{
      runId:args.runId,
      chatId:args.chatId,
      initialTabId:args.tabId,
      target:{tabId:args.tabId},
      workTabId:undefined,
      agentTabs:new Set(),
      webResponses:new Map(),
      workerTabs:new Map(),
      sharedTabGrants,
      revokedSharedTabs:new Set(),
      controller:new AbortController(),
    });return true;
  }
  private webTargetKey(raw:string){
    const url=new URL(raw);
    return ['http:','https:'].includes(url.protocol)?url.host+url.pathname+url.search:undefined;
  }
  private webPolicy(active:ActiveRun){
    return {
      assertWebTarget:(raw:string)=>{
        const key=this.webTargetKey(raw);
        if(!key)return;
        const preference=active.sourcePreference;
        if(preference?.mode==='only'&&!matchesResearchSource(raw,preference.sources)){
          throw Object.assign(new Error('网页超出用户确认的来源范围'),{code:'WEB_SOURCE_OUT_OF_SCOPE'});
        }
        const state=active.webResponses.get(key);
        if(state?.status===401||state?.status===403){
          throw Object.assign(new Error(`此任务已收到 HTTP ${state.status}，请使用其他授权来源`),{code:'WEB_TARGET_BLOCKED'});
        }
        if(state?.status===429&&(state.retryAt??0)>Date.now()){
          throw Object.assign(new Error('目标站点要求等待后再读取'),{code:'WEB_TARGET_RATE_LIMITED'});
        }
      },
      recordWebResponse:(requested:string,actual:string,status:number,retryAfterMs?:number)=>{
        if(status!==401&&status!==403&&status!==429)return;
        for(const raw of [requested,actual]){
          const key=this.webTargetKey(raw);
          if(key)active.webResponses.set(key,{status,...(status===429?{retryAt:Date.now()+(retryAfterMs??30_000)}:{})});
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
  private isTabAllowed(active:ActiveRun,tabId:string){
    if(!tabId||typeof tabId!=='string')return false;
    this.pruneSharedGrants(active);
    return tabId===active.initialTabId||tabId===active.target.tabId||active.agentTabs.has(tabId)||active.sharedTabGrants.has(tabId);
  }
  private assertSharedTabAccess(active:ActiveRun,tabId:string){
    if(!tabId||typeof tabId!=='string')throw new Error('无效标签页 ID');
    this.pruneSharedGrants(active);
    if(tabId===active.initialTabId||tabId===active.target.tabId||active.agentTabs.has(tabId))return;
    if(active.sharedTabGrants.has(tabId)){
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
  cancel(runId:string){
    const active=this.get(runId);
    if(active.controller.signal.aborted)return true;
    active.controller.abort();
    if(active.agentTabs.has(active.target.tabId))active.target.tabId=active.initialTabId;
    for(const workerId of active.workerTabs?.keys()??[])this.closeResearchTab(active,workerId);
    for(const tabId of active.agentTabs){
      const tab=this.tabs.items?.find(item=>item.id===tabId);
      if(tab?.hidden||tab?.transient)this.tabs.close(tabId);
    }
    const prefix=runId+':worker:';
    for(const p of [...this.permissions])if(p.runId===runId||p.runId.startsWith(prefix))p.resolve('deny');
    return true;
  }
  setResearchLock(runId:string,locked:boolean){
    const active=this.actives.get(runId);
    if(!active)return;
    active.researchLocked=locked;
    if(locked){
      for(const workerId of active.workerTabs?.keys()??[])this.closeResearchTab(active,workerId);
      active.researchOrigins=undefined;
      active.researchUrls=undefined;
    }
  }
  setResearchScope(runId:string,origins:unknown,urls?:unknown){
    const active=this.get(runId);
    if(active.runId!==runId)throw new Error('只能为父任务确认调研范围');
    const next=Array.isArray(origins)?new Set(origins.map(researchOrigin)):undefined;
    for(const workerId of active.workerTabs?.keys()??[])this.closeResearchTab(active,workerId);
    const exact=Array.isArray(urls)&&urls.length?new Set(urls.map(researchUrl)):undefined;
    if(exact&&[...exact].some(url=>!next?.has(researchOrigin(url))))throw new Error('调研网址超出批准的来源');
    active.researchUrls=exact;
    active.researchOrigins=next?.size?next:undefined;
    if(active.researchOrigins)active.researchLocked=false;
  }
  private closeResearchTab(active:ActiveRun,workerId:string){
    const tabId=active.workerTabs?.get(workerId);
    if(!tabId)return;
    active.workerTabs?.delete(workerId);
    active.agentTabs.delete(tabId);
    if(this.owners.get(tabId)===active.runId)this.owners.delete(tabId);
    if(this.tabs.items.some(t=>t.id===tabId))this.tabs.close(tabId);
    this.changed();
  }
  finish(runId:string){
    const active=this.actives.get(runId);
    if(active){
      this.cancel(runId);
      this.actives.delete(runId);
      for(const [tabId,owner] of this.owners)if(owner===runId)this.owners.delete(tabId);
      const prefix=runId+':worker:';
      this.permissions=this.permissions.filter(p=>p.runId!==runId&&!p.runId.startsWith(prefix));
      this.changed();
    }
    return true;
  }
  reset(){
    for(const runId of [...this.actives.keys()])this.finish(runId);
    this.grants.clear();this.permissions=[];this.tabLocks.clear();
    void this.tools.clearImages();this.tools=new BrowserTools(this.tabs,this.screenshotDirectory);this.changed();
  }
  clearImages(){return this.tools.clearImages();}
  forget(tabId:string){this.tools.forget(tabId);}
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
  private async authorize(runId:string,scope:string,detail:string,options?:{critical?:boolean}){
    const active=this.get(runId),signal=active.controller.signal;signal.throwIfAborted();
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
          if(tab.hidden&&!tab.researchReady){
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
        this.tools.clearTabSnapshots(tab.id);
        await this.tools.clearImages(tab.id);
        if(!this.tabs.items.includes(tab)||wc.isDestroyed?.()||this.owners.get(tab.id)!==active.runId){
          throw Object.assign(new Error('接管标签页已关闭或已不属于当前任务'),{code:'HANDOFF_TAB_UNAVAILABLE'});
        }
        return {tabId:tab.id,currentUrl,currentOrigin,title:tab.title||'',revision:tab.revision};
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
      if(method==='browser.run'&&args?.name==='browser_eval'&&error?.executionStarted===undefined){
        throw evalError(typeof error?.code==='string'?error.code:'EVAL_NOT_STARTED',error instanceof Error?error.message:String(error),false,{executionState:'not_started'});
      }
      throw error;
    });
  }

  private async executeInner(method:string,args:any):Promise<any>{
    if(method==='run.register')return this.register(args);
    if(method==='run.cancel')return this.cancel(args.runId);
    if(method==='run.end')return this.finish(args.runId);
    const active=this.get(args.runId);active.controller.signal.throwIfAborted();
    if(method==='run.handoff.pending'||method==='browser.handoff_state')return this.handoff(active,method==='browser.handoff_state',args.tabId);
    if(method==='image.resolve'){
      if(!this.images||!Array.isArray(args.attachmentIds)||args.attachmentIds.length>5)throw new Error('无效图片请求');
      return Promise.all(args.attachmentIds.map((id:string)=>this.images!.image(active.chatId,id)));
    }
    if(method==='toolResult.save'){
      if(!this.toolResults)throw new Error('结果外存功能未配置');
      return this.toolResults.save(active.chatId,args.tool,args.content);
    }
    if(method==='toolResult.read'){
      if(!this.toolResults)throw new Error('结果外存功能未配置');
      return this.toolResults.read(active.chatId,args.ref,{offset:args.offset,limit:args.limit,query:args.query});
    }
    if(method==='artifact.submit'){
      if(!this.artifacts||args.scoped!==true)throw new Error('本轮产物工作区未配置');
      return this.artifacts.submit(active.chatId,active.runId,args.name,args,args.prior,active.controller.signal);
    }
    if(method==='artifact.write'){
      if(!this.artifacts)throw new Error('产物工作区未配置');
      return this.artifacts.write(active.chatId,args.name,args.content,args.encoding==='base64'?'base64':'utf8',args.scoped===true?active.runId:undefined);
    }
    if(method==='artifact.edit'){
      if(!this.artifacts)throw new Error('产物工作区未配置');
      return this.artifacts.edit(active.chatId,args.name,args.edits,args.scoped===true?active.runId:undefined);
    }
    if(method==='artifact.read'){
      if(!this.artifacts)throw new Error('产物工作区未配置');
      if(args.scoped===true){
        try{return await this.artifacts.read(active.chatId,this.artifacts.draftName(active.runId,args.name),{offset:args.offset,limit:args.limit});}
        catch(err:any){if(err?.code==='ENOENT'||String(err?.message||'').includes('不存在'))return this.artifacts.read(active.chatId,args.name,{offset:args.offset,limit:args.limit});throw err;}
      }
      return this.artifacts.read(active.chatId,args.name,{offset:args.offset,limit:args.limit});
    }
    if(method==='artifact.list'){
      if(!this.artifacts)throw new Error('产物工作区未配置');
      return this.artifacts.list(active.chatId,{includeInternal:args?.includeInternal===true,deliverablesOnly:args?.deliverablesOnly===true,runId:args.scoped===true?active.runId:undefined});
    }
    if(method==='doc.resolve'){
      if(typeof args.artifactName==='string'&&args.artifactName.trim()){
        if(!this.artifacts)throw new Error('产物工作区未配置');
        return {path:await this.artifacts.resolveExisting(active.chatId,args.scoped===true?this.artifacts.draftName(active.runId,args.artifactName):args.artifactName)};
      }
      if(typeof args.path==='string'&&path.isAbsolute(args.path)){
        const resolved=path.resolve(args.path);
        await this.authorize(args.runId,'file:'+resolved,'读取本地文档\n'+resolved);
        active.controller.signal.throwIfAborted();
        return {path:resolved};
      }
      throw new Error('请提供 artifactName 或本地绝对路径 path');
    }
    if(method==='workspace.status')return this.sandbox.status(active.controller.signal);
    if(method==='workspace.exec'){
      const artifacts=this.artifacts;
      if(!artifacts)throw new Error('产物工作区未配置');
      const runId=args.scoped===true?active.runId:undefined;
      return this.sandbox.execute({
        args,
        readInput:async input=>{
          if(input.attachmentId){
            if(!this.images)throw new Error('附件服务未配置');
            return (await this.images.original(active.chatId,input.attachmentId)).bytes;
          }
          const source=await artifacts.resolveAnalysisInput(active.chatId,input.artifact,runId);
          const file=await open(source,'r');
          try{
            const stat=await file.stat();
            if(!stat.isFile()||stat.size>MAX_ARTIFACT_BYTES)throw new Error('分析输入必须是 10 MiB 以内的普通产物文件');
            const bytes=Buffer.alloc(stat.size+1);
            let offset=0;
            while(offset<bytes.length){
              const {bytesRead}=await file.read(bytes,offset,bytes.length-offset,null);
              if(!bytesRead)break;
              offset+=bytesRead;
            }
            if(offset!==stat.size)throw new Error('分析输入在读取期间发生变化');
            return bytes.subarray(0,offset);
          }finally{await file.close();}
        },
        publish:(name,bytes)=>artifacts.write(active.chatId,name,bytes.toString('base64'),'base64',runId),
        authorize:()=>{
          const pkgs=Array.isArray(args.packages)&&args.packages.length?`\n临时安装 Python 包：${args.packages.join(', ')}`:'';
          return this.authorize(active.runId,'workspace:analysis','将本次 Python 代码和选中的输入文件发送到 Modal 运行分析'+pkgs,{critical:true}).then(()=>{});
        },
        signal:active.controller.signal,
      });
    }
    if(method==='research.preference'){
      const active=this.get(args.runId);
      if(active.runId!==args.runId||!['prefer','only'].includes(args.mode)||!Array.isArray(args.sources)||
        !args.sources.length||args.sources.length>12)throw new Error('无效的调研来源偏好');
      active.sourcePreference={mode:args.mode,sources:args.sources.map(researchUrl)};
      return true;
    }
    if(method==='research.lock'){
      if(typeof args.runId!=='string'||args.runId!==active.runId)throw new Error('只能锁定父任务的调研范围');
      this.setResearchLock(active.runId,Boolean(args.locked));
      return true;
    }
    if(method==='tab.createIsolated'){
      if(active.researchLocked||typeof args.runId!=='string'||!args.runId.startsWith(active.runId+':worker:')||!active.researchOrigins?.size)throw new Error('创建调研标签页需要用户先确认来源范围');
      const existingTabId=active.workerTabs?.get(args.runId);
      if(existingTabId&&this.tabs.items.some(t=>t.id===existingTabId))return {tabId:existingTabId};
      if(existingTabId)throw new Error('子任务的调研标签页已关闭');
      const tabId=this.tabs.create('',{hidden:true,activate:false,researchOrigins:active.researchOrigins,researchUrls:active.researchUrls,agentWork:true});
      this.claimTab(active.runId,tabId);
      active.agentTabs.add(tabId);
      (active.workerTabs??=new Map()).set(args.runId,tabId);
      this.changed();
      return {tabId};
    }
    if(method==='tab.closeIsolated'){
      this.closeResearchTab(active,args.runId);
      return true;
    }
    if(method==='browser.run'){
      if(args.name==='browser_search')throw Object.assign(new Error('请使用 web_search 查找候选来源'),{code:'TOOL_NOT_ALLOWED'});
      this.assertBrowserAvailable(active);
      if(typeof args.name!=='string'||!args.args||typeof args.args!=='object'||Array.isArray(args.args))throw new Error('无效网页工具参数');
      const workerTabId=args.runId!==active.runId?active.workerTabs?.get(args.runId):undefined;
      if(workerTabId){
        if(!researchTools.has(args.name)||('tabId' in args.args&&args.args.tabId!==workerTabId)){
          throw new Error('调研子任务只能在自己的后台标签页使用只读网页工具');
        }
        const allowed=active.researchOrigins;
        const guarded=(url:unknown)=>{
          if(!allowed?.has(researchOrigin(url))||(active.researchUrls&&!active.researchUrls.has(researchUrl(url))))throw new Error('网站超出已确认的调研来源范围');
        };
        return this.withTabLock(workerTabId,async()=>{
          active.controller.signal.throwIfAborted();
          this.assertBrowserAvailable(active);
          if(active.workerTabs?.get(args.runId)!==workerTabId)throw new Error('调研标签页已关闭');
          await this.tabs.get(workerTabId).researchReady;
          active.controller.signal.throwIfAborted();
          const tab=this.tabs.get(workerTabId);
          const expectedRevision=tab.revision;
          if(args.name==='browser_navigate'){
            if(args.args.target==='new'||args.args.activate===true){
              throw new Error('调研子任务只能在自己的后台标签页导航，不能新建或激活前台标签页');
            }
            guarded(args.args.url);
          }
          const input=args.name==='browser_read'?{...args.args,mode:'article',sameOriginOnly:true}:(args.name==='browser_navigate'?{...args.args,target:'current',activate:false}:args.args);
          const result:any=await this.tools.run(args.name,input,{tabId:workerTabId},async (scope,detail)=>{
            if(!scope.startsWith('web:'))throw new Error('调研不能请求额外权限');
            guarded(detail);
          },active.controller.signal,{...this.webPolicy(active),isAgentTab:id=>id===workerTabId,isTabAllowed:id=>id===workerTabId});
          active.controller.signal.throwIfAborted();
          if(active.workerTabs?.get(args.runId)!==workerTabId)throw new Error('调研标签页已关闭');
          if(args.name==='browser_read'){
            const liveTab=this.tabs.get(workerTabId);
            const resp=liveTab.lastMainResponse;
            if(liveTab.revision!==expectedRevision){
              result.evidenceError='读取期间页面已导航变化，原页面证据已失效';
            }else if(liveTab.error){
              result.evidenceError=`页面加载失败：${liveTab.error}`;
            }else{
              guarded(result.url);
              if(!resp||resp.revision!==liveTab.revision){
                result.evidenceError='未记录到当前页面的有效 HTTP 响应';
              }else if(resp.statusCode<200||resp.statusCode>=300){
                result.evidenceError=`页面返回 HTTP ${resp.statusCode}，非 2xx 有效正文响应`;
              }else if(typeof result?.text!=='string'||!result.text.trim()){
                result.evidenceError='页面未读取到有效正文内容';
              }else{
                const url=new URL(result.url);url.username='';url.password='';url.hash='';
                result.researchEvidence={id:randomUUID(),accessedAt:Date.now(),url:url.href,origin:url.origin,statusCode:resp.statusCode,revision:liveTab.revision,title:String(result.title||url.hostname).slice(0,200),excerpt:result.text.trim().slice(0,800)};
              }
            }
          }
          return {result,tabId:workerTabId};
        });
      }
      if(active.researchLocked&&args.name!=='readImage'){
        throw new Error('调研计划等待用户确认，确认前已锁定网页访问');
      }
      if(active.researchOrigins||args.runId!==active.runId&&!['web_search','web_fetch','readImage'].includes(args.name)){
        throw new Error('网页工具只能由已分配调研标签页的子任务使用');
      }
      const runTargetBase=active.target;
      return this.withTabLock('run:'+active.runId,async()=>{
        this.assertBrowserAvailable(active);
        active.controller.signal.throwIfAborted();
        if(args.name==='readImage'){
          if(!this.images)throw new Error('图片功能未配置');
          const source=args.args.source;
          if(Object.keys(args.args).some(key=>key!=='source')||!source||typeof source!=='object'||Array.isArray(source))throw new Error('无效图片来源');
          let result;
          if(source.type==='attachment'&&Object.keys(source).every(key=>key==='type'||key==='id'))result=await this.images.image(active.chatId,source.id);
          else if(source.type==='file'&&Object.keys(source).every(key=>key==='type'||key==='path'))result=await this.images.local(active.chatId,source.path,(scope,detail)=>this.authorize(args.runId,scope,detail).then(()=>{}),active.controller.signal);
          else throw new Error('图片来源必须是附件 ID 或本地绝对路径');
          active.controller.signal.throwIfAborted();return {result,tabId:runTargetBase.tabId};
        }
        if(args.name==='web_search'||args.name==='web_fetch'){
          let authorization=Promise.resolve();
          const denied=new Map<string,Error>();
          const preference=active.sourcePreference;
          const input=args.name==='web_search'&&!args.args.domain&&preference?.mode==='only'&&preference.sources.length===1?
            {...args.args,domain:new URL(preference.sources[0]).hostname}:args.args;
          const result=await this.tools.run(args.name,input,runTargetBase,(scope,detail)=>{
            const decision=authorization.then(async()=>{
              if(denied.has(scope))throw denied.get(scope);
              try{await this.authorize(args.runId,scope,detail);}
              catch(error){
                if((error as {code?:string}).code==='WEB_AUTH_DENIED')denied.set(scope,error as Error);
                throw error;
              }
            });
            authorization=decision.catch(()=>{});
            return decision;
          },active.controller.signal,{
            ...this.webPolicy(active),
            workTabId:active.workTabId,
            setWorkTab:id=>{active.workTabId=id;active.agentTabs.add(id);},
            isAgentTab:id=>active.agentTabs.has(id),
            protectedTabs:active.handedOffTabs,
            claimTab:id=>this.claimTab(active.runId,id),
          });
          active.controller.signal.throwIfAborted();
          const tabContext=this.liveTabContext(runTargetBase.tabId,active);
          return {result,tabId:runTargetBase.tabId,...(tabContext?{tabContext}:{})};
        }
        const explicitReadTab=
          args.name==='browser_read'&&typeof args.args.tabId==='string'&&args.args.tabId.trim()
            ?args.args.tabId.trim()
            :undefined;
        const explicitEvalTab=args.name==='browser_eval'&&typeof args.args.tabId==='string'&&args.args.tabId.trim()?args.args.tabId.trim():undefined;
        const canEvaluateTab=(id:string)=>{
          this.pruneSharedGrants(active);
          return !active.revokedSharedTabs.has(id)&&!active.handedOffTabs?.has(id)&&(id===active.initialTabId||active.agentTabs.has(id));
        };
        if(args.name==='browser_eval'&&!canEvaluateTab(explicitEvalTab??runTargetBase.tabId))throw evalError('EVAL_TAB_FORBIDDEN','目标标签页没有脚本执行控制权；共享只读页不允许执行任意 JavaScript');
        if(explicitReadTab){
          this.assertSharedTabAccess(active,explicitReadTab);
        }else if(args.name==='browser_select'){
          this.pruneSharedGrants(active);
          if(active.revokedSharedTabs.has(args.args.tabId)){
            throw new Error('共享标签页已跳转或关闭，授权已自动失效');
          }
          if(!this.isTabAllowed(active,args.args.tabId))throw new Error('目标标签页未授权访问');
        }
        const destination=explicitReadTab??explicitEvalTab??(args.name==='browser_select'?args.args.tabId:runTargetBase.tabId);
        if(!explicitReadTab){
          this.claimTab(active.runId,destination);
        }
        const runTarget=explicitReadTab||explicitEvalTab?{tabId:destination}:runTargetBase;
        const result=await this.withTabLock(destination,async()=>{
          this.assertBrowserAvailable(active);
          const tab=this.tabs.get(destination);
          const canDirectlyInteract=/^browser_(?:eval|click|input|mouse|press|drag|hover|upload_file|scroll|select_option)$/.test(args.name);
          if(canDirectlyInteract&&active.sharedTabGrants.has(destination)&&!active.agentTabs.has(destination)){
            throw Object.assign(new Error('共享标签页只允许读取'),{code:'BROWSER_TAB_PROTECTED'});
          }
          if(active.sourcePreference?.mode==='only'){
            if(canDirectlyInteract||args.name==='browser_read'){
              this.webPolicy(active).assertWebTarget(tab.view.webContents.getURL());
            }
          }
          const guard=canDirectlyInteract&&(!active.agentTabs.has(destination)||tab.agentWork===false);
          if(guard)tab.agentNavigationGuards=(tab.agentNavigationGuards??0)+1;
          try{
            return await this.tools.run(args.name,args.args,runTarget,(scope,detail,options)=>this.authorize(args.runId,scope,detail,options).then(()=>{}),active.controller.signal,{
            ...this.webPolicy(active),
            releaseAgentTab:id=>{
              active.agentTabs.delete(id);
              if(this.owners.get(id)===active.runId)this.owners.delete(id);
            },
            protectedTabs:active.handedOffTabs,
            claimTab:id=>this.claimTab(active.runId,id),
            workTabId:active.workTabId,
            setWorkTab:id=>{active.workTabId=id;active.agentTabs.add(id);},
            markAgentTab:id=>{active.agentTabs.add(id);},
            isAgentTab:id=>active.agentTabs.has(id),
            isTabAllowed:id=>this.isTabAllowed(active,id),
            canEvaluateTab,
            resolveAttachment:async id=>{
              if(!this.images)throw Object.assign(new Error('当前聊天附件不可用'),{code:'ATTACHMENT_NOT_FOUND',path:'source.id'});
              return this.images.original(active.chatId,id);
            },
          });
          }finally{
            if(guard)tab.agentNavigationGuards=Math.max(0,(tab.agentNavigationGuards??1)-1);
          }
        });
        if(args.name!=='browser_tabs'){
          const curTab=(this.tabs.items as any[])?.find?.(t=>t.id===active.target.tabId);
          const curUrl=curTab?.view?.webContents?.getURL?.()||curTab?.url||'';
          if(curTab&&!curTab.hidden&&/^(?:https?|artifact):/.test(curUrl)){
            active.browserVisibleActive=true;
          }
        }
        this.changed();
        const tabContext=this.liveTabContext(runTargetBase.tabId,active);
        return {result,tabId:runTargetBase.tabId,...(tabContext?{tabContext}:{})};
      });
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
      if(!this.downloads)throw new Error('桌面下载能力不可用');
      const {server,tool}=args,effect=this.effect(server,tool);
      if(method==='mcp.effect.prepare'){
        if(!args.input||typeof args.input!=='object'||Array.isArray(args.input))throw new Error('无效工具参数');
        delete active.effectTicket;
        const detail=effect.prepare(args.input).slice(0,4000);
        await this.authorize(args.runId,effectScopePrefix(server)+tool,detail+'\n保存到 '+this.downloads.directory());
        this.get(args.runId).controller.signal.throwIfAborted();
        const id=randomUUID();
        active.effectTicket={id,server,tool};
        return id;
      }
      const ticket=active.effectTicket;
      if(!ticket||ticket.id!==args.ticket||ticket.server!==server||ticket.tool!==tool)throw new Error('工具操作尚未授权或授权已失效');
      delete active.effectTicket;
      const transfer=effect.transfer(args.result);
      return this.downloads.save(transfer.url,transfer.filename,active.controller.signal);
    }
    throw new Error('不支持的桌面能力');
  }
}
