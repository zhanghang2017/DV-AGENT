import {randomUUID} from 'node:crypto';
import type {BrowserTools} from './browser-tools.js';
import type {ChatImages} from './chat-images.js';
import type {Tabs} from './tabs.js';
import {evalError} from './browser-eval.js';
import {createPageKey} from './page-key.js';
import {researchOrigin,researchUrl} from './research-scope.js';

const researchTools=new Set(['browser_navigate','browser_read','browser_wait','browser_screenshot']);

export interface BrowserHostContext {
  tabs:Tabs;
  tools:BrowserTools;
  images?:ChatImages;
  get(runId:string):any;
  assertBrowserAvailable(active:any):void;
  withTabLock<T>(key:string,fn:()=>Promise<T>):Promise<T>;
  authorize(runId:string,scope:string,detail:string,options?:{critical?:boolean}):Promise<boolean>;
  webPolicy(active:any):Record<string,any>;
  setResearchLock(runId:string,locked:boolean):void;
  claimTab(runId:string,tabId:string):void;
  releaseOwnerIfMatch(tabId:string,runId:string):void;
  closeResearchTab(active:any,workerRunId:string):void;
  pruneSharedGrants(active:any):void;
  assertSharedTabAccess(active:any,tabId:string):void;
  isTabAllowed(active:any,tabId:string):boolean;
  liveTabContext(tabId:string,active:any):any;
  changed():void;
}

export const BROWSER_HOST_METHODS = new Set([
  'research.preference',
  'research.lock',
  'tab.createIsolated',
  'tab.closeIsolated',
  'tab.state',
  'browser.run',
]);

export async function handleBrowserHostMethod(
  ctx:BrowserHostContext,
  active:any,
  method:string,
  args:any,
):Promise<any>{
  if(method==='research.preference'){
    const target=ctx.get(args.runId);
    if(target.runId!==args.runId||!['prefer','only'].includes(args.mode)||!Array.isArray(args.sources)||
      !args.sources.length||args.sources.length>12)throw new Error('无效的调研来源偏好');
    target.sourcePreference={mode:args.mode,sources:args.sources.map(researchUrl)};
    return true;
  }
  if(method==='research.lock'){
    if(typeof args.runId!=='string'||args.runId!==active.runId)throw new Error('只能锁定父任务的调研范围');
    ctx.setResearchLock(active.runId,Boolean(args.locked));
    return true;
  }
  if(method==='tab.createIsolated'){
    if(active.researchLocked||typeof args.runId!=='string'||!args.runId.startsWith(active.runId+':worker:')||!active.researchOrigins?.size)throw new Error('创建调研标签页需要用户先确认来源范围');
    const existingTabId=active.workerTabs?.get(args.runId);
    if(existingTabId&&ctx.tabs.items.some(t=>t.id===existingTabId))return {tabId:existingTabId};
    if(existingTabId)throw new Error('子任务的调研标签页已关闭');
    const tabId=ctx.tabs.create('',{hidden:true,activate:false,researchOrigins:active.researchOrigins,researchUrls:active.researchUrls,agentWork:true});
    ctx.claimTab(active.runId,tabId);
    active.agentTabs.add(tabId);
    (active.workerTabs??=new Map()).set(args.runId,tabId);
    ctx.changed();
    return {tabId};
  }
  if(method==='tab.closeIsolated'){
    ctx.closeResearchTab(active,args.runId);
    return true;
  }
  if(method==='tab.state'){
    ctx.pruneSharedGrants(active);
    const reqTabId=typeof args?.tabId==='string'&&args.tabId.trim()?args.tabId.trim():active.target.tabId;
    const profileId=typeof active?.profileId==='string'?active.profileId:(typeof args?.profileId==='string'?args.profileId:'');
    const tab=(ctx.tabs.items as any[])?.find?.(t=>t.id===reqTabId);
    if(!tab){
      return {tabId:reqTabId,profileId,exists:false,closed:true,accessible:false,url:'',pageKey:'',pageRevision:0,revision:0};
    }
    const accessible=ctx.isTabAllowed(active,reqTabId)&&!active.revokedSharedTabs.has(reqTabId);
    const url=tab.view?.webContents?.getURL?.()||tab.url||'';
    const pageKey=createPageKey(url);
    const pageRevision=typeof tab.revision==='number'?tab.revision:0;
    return {
      tabId:reqTabId,
      profileId,
      exists:true,
      closed:false,
      accessible,
      url,
      pageKey,
      pageRevision,
      revision:pageRevision,
    };
  }
  if(method!=='browser.run')throw new Error('不支持的浏览器能力');

  if(args.name==='browser_search')throw Object.assign(new Error('请使用 web_search 查找候选来源'),{code:'TOOL_NOT_ALLOWED'});
  ctx.assertBrowserAvailable(active);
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
    return ctx.withTabLock(workerTabId,async()=>{
        active.controller.signal.throwIfAborted();
        ctx.assertBrowserAvailable(active);
        if(active.workerTabs?.get(args.runId)!==workerTabId)throw new Error('调研标签页已关闭');
        await ctx.tabs.get(workerTabId).researchReady;
        active.controller.signal.throwIfAborted();
        const tab=ctx.tabs.get(workerTabId);
        const expectedRevision=tab.revision;
        if(args.name==='browser_navigate'){
          if(args.args.target==='new'||args.args.activate===true||args.args.showInTabBar===true){
            throw new Error('调研子任务只能在自己的后台标签页导航，不能新建或激活前台标签页');
          }
          guarded(args.args.url);
        }
        const input=args.name==='browser_read'?{...args.args,mode:'article',sameOriginOnly:true}:(args.name==='browser_navigate'?{...args.args,target:'current',activate:false,showInTabBar:false}:args.args);
        const result:any=await ctx.tools.run(args.name,input,{tabId:workerTabId},async (scope,detail)=>{
          if(!scope.startsWith('web:'))throw new Error('调研不能请求额外权限');
          guarded(detail);
        },active.controller.signal,{...ctx.webPolicy(active),isAgentTab:id=>id===workerTabId,isTabAllowed:id=>id===workerTabId});
        active.controller.signal.throwIfAborted();
        if(active.workerTabs?.get(args.runId)!==workerTabId)throw new Error('调研标签页已关闭');
        if(args.name==='browser_read'){
          const liveTab=ctx.tabs.get(workerTabId);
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
  return ctx.withTabLock('run:'+active.runId,async()=>{
      ctx.assertBrowserAvailable(active);
      active.controller.signal.throwIfAborted();
      if(args.name==='readImage'){
        if(!ctx.images)throw new Error('图片功能未配置');
        const source=args.args.source;
        if(Object.keys(args.args).some(key=>key!=='source')||!source||typeof source!=='object'||Array.isArray(source))throw new Error('无效图片来源');
        let result;
        if((source.type==='attachment'||source.type==='imageRef')&&Object.keys(source).every(key=>key==='type'||key==='id'))result=await ctx.images.image(active.chatId,source.id);
        else if(source.type==='file'&&Object.keys(source).every(key=>key==='type'||key==='path'))result=await ctx.images.local(active.chatId,source.path,(scope,detail)=>ctx.authorize(args.runId,scope,detail).then(()=>{}),active.controller.signal);
        else throw new Error('图片来源必须是附件 ID、图片引用 ID 或本地绝对路径');
        active.controller.signal.throwIfAborted();return {result,tabId:runTargetBase.tabId};
      }
      if(args.name==='web_search'||args.name==='web_fetch'){
        let authorization=Promise.resolve();
        const denied=new Map<string,Error>();
        const preference=active.sourcePreference;
        const input=args.name==='web_search'&&!args.args.domain&&preference?.mode==='only'&&preference.sources.length===1?
          {...args.args,domain:new URL(preference.sources[0]).hostname}:args.args;
        const result=await ctx.tools.run(args.name,input,runTargetBase,(scope,detail)=>{
          const decision=authorization.then(async()=>{
            if(denied.has(scope))throw denied.get(scope);
            try{await ctx.authorize(args.runId,scope,detail);}
            catch(error){
              if((error as {code?:string}).code==='WEB_AUTH_DENIED')denied.set(scope,error as Error);
              throw error;
            }
          });
          authorization=decision.catch(()=>{});
          return decision;
        },active.controller.signal,{
          ...ctx.webPolicy(active),
          workTabId:active.workTabId,
          setWorkTab:id=>{active.workTabId=id;active.agentTabs.add(id);},
          isAgentTab:id=>active.agentTabs.has(id),
          protectedTabs:active.handedOffTabs,
          claimTab:id=>ctx.claimTab(active.runId,id),
        });
        active.controller.signal.throwIfAborted();
        const tabContext=ctx.liveTabContext(runTargetBase.tabId,active);
        return {result,tabId:runTargetBase.tabId,...(tabContext?{tabContext}:{})};
      }
      const explicitReadOnlyTab=
        (args.name==='browser_read'||args.name==='browser_screenshot')&&typeof args.args.tabId==='string'&&args.args.tabId.trim()
          ?args.args.tabId.trim()
          :undefined;
      const explicitEvalTab=args.name==='browser_eval'&&typeof args.args.tabId==='string'&&args.args.tabId.trim()?args.args.tabId.trim():undefined;
      const canEvaluateTab=(id:string)=>{
        ctx.pruneSharedGrants(active);
        return !active.revokedSharedTabs.has(id)&&!active.handedOffTabs?.has(id)&&(id===active.initialTabId||active.agentTabs.has(id));
      };
      const destination=explicitReadOnlyTab??explicitEvalTab??(args.name==='browser_select'?args.args.tabId:runTargetBase.tabId);
      const canDirectlyInteract=/^browser_(?:eval|click|input|mouse|press|drag|hover|upload_file|scroll|select_option)$/.test(args.name);
      const isInPlaceNav=(args.name==='browser_navigate'&&args.args?.target!=='new')||/^browser_(?:back|forward|reload)$/.test(args.name);
      const isTabAgnostic=args.name==='browser_tabs'||args.name==='browser_open'||(args.name==='browser_navigate'&&args.args?.target==='new');
      const assertDestinationAccess=()=>{
        if(isTabAgnostic)return;
        if(args.name==='browser_eval'&&!canEvaluateTab(destination))throw evalError('EVAL_TAB_FORBIDDEN','目标标签页没有脚本执行控制权；共享只读页不允许执行任意 JavaScript');
        if(explicitReadOnlyTab){
          ctx.assertSharedTabAccess(active,explicitReadOnlyTab);
        }else if(args.name==='browser_select'){
          ctx.pruneSharedGrants(active);
          if(active.revokedSharedTabs.has(args.args.tabId)&&!active.agentTabs.has(args.args.tabId)&&args.args.tabId!==active.initialTabId){
            throw new Error('共享标签页已跳转或关闭，授权已自动失效');
          }
          if(!ctx.isTabAllowed(active,args.args.tabId))throw new Error('目标标签页未授权访问');
        }else{
          ctx.assertSharedTabAccess(active,destination);
          if((canDirectlyInteract||isInPlaceNav)&&active.sharedTabGrants.has(destination)&&!active.agentTabs.has(destination)&&destination!==active.initialTabId){
            throw Object.assign(new Error('共享标签页只允许读取'),{code:'BROWSER_TAB_PROTECTED'});
          }
        }
      };
      assertDestinationAccess();
      if(!explicitReadOnlyTab){
        ctx.claimTab(active.runId,destination);
      }
      const runTarget=explicitReadOnlyTab||explicitEvalTab?{tabId:destination}:runTargetBase;
      const result=await ctx.withTabLock(destination,async()=>{
        ctx.assertBrowserAvailable(active);
        active.controller.signal.throwIfAborted();
        assertDestinationAccess();
        const tab=ctx.tabs.get(destination);
        if(active.sourcePreference?.mode==='only'){
          if(canDirectlyInteract||args.name==='browser_read'||args.name==='browser_screenshot'){
            ctx.webPolicy(active).assertWebTarget(tab.view.webContents.getURL());
          }
        }
        const guard=canDirectlyInteract&&(!active.agentTabs.has(destination)||tab.agentWork===false);
        if(guard)tab.agentNavigationGuards=(tab.agentNavigationGuards??0)+1;
        try{
          const toolResult=await ctx.tools.run(args.name,args.args,runTarget,(scope,detail,options)=>ctx.authorize(args.runId,scope,detail,options).then(()=>{
            active.controller.signal.throwIfAborted();
            assertDestinationAccess();
          }),active.controller.signal,{
          ...ctx.webPolicy(active),
          releaseAgentTab:id=>{
            active.agentTabs.delete(id);
            ctx.releaseOwnerIfMatch(id,active.runId);
          },
          protectedTabs:active.handedOffTabs,
          claimTab:id=>ctx.claimTab(active.runId,id),
          workTabId:active.workTabId,
          setWorkTab:id=>{active.workTabId=id;active.agentTabs.add(id);},
          markAgentTab:id=>{active.agentTabs.add(id);},
          isAgentTab:id=>active.agentTabs.has(id),
          isTabAllowed:id=>ctx.isTabAllowed(active,id),
          canEvaluateTab,
          resolveAttachment:async id=>{
            if(!ctx.images)throw Object.assign(new Error('当前聊天附件不可用'),{code:'ATTACHMENT_NOT_FOUND',path:'source.id'});
            return ctx.images.original(active.chatId,id);
          },
        });
          if(args.name==='browser_read'||args.name==='browser_screenshot'){
            assertDestinationAccess();
          }
          return toolResult;
        }finally{
          if(guard)tab.agentNavigationGuards=Math.max(0,(tab.agentNavigationGuards??1)-1);
        }
      });
      if(args.name!=='browser_tabs'){
        const curTab=(ctx.tabs.items as any[])?.find?.(t=>t.id===active.target.tabId);
        const curUrl=curTab?.view?.webContents?.getURL?.()||curTab?.url||'';
        if(curTab&&!curTab.hidden&&/^(?:https?|artifact):/.test(curUrl)){
          active.browserVisibleActive=true;
        }
      }
      if(args.name==='browser_screenshot'&&ctx.images&&result&&typeof result==='object'&&typeof (result as any).path==='string'&&!(result as any).attachmentId){
        try{
          const staged=await ctx.images.local(active.chatId,(result as any).path,async()=>{},active.controller.signal);
          if(staged?.meta?.id)(result as any).attachmentId=staged.meta.id;
        }catch{}
      }
      ctx.changed();
      const tabContext=ctx.liveTabContext(runTargetBase.tabId,active);
      return {result,tabId:runTargetBase.tabId,...(tabContext?{tabContext}:{})};
    });
}
