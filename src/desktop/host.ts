import {randomUUID} from 'node:crypto';
import {BrowserTools} from './browser-tools.js';
import type {Tabs} from './tabs.js';
import {builtinPackages,type BuiltinSkillPackage,type PngToolEffect} from './builtin-packages.js';
import type {ChatImages} from './chat-images.js';
import type {ToolResults} from './tool-results.js';

interface PngDownloads {
  directory():string;
  save(url:string,filename:string,signal:AbortSignal):Promise<unknown>;
}
interface EffectTicket {id:string;server:string;tool:string}
const effectScopePrefix=(server:string)=>'mcp-effect:'+encodeURIComponent(server)+':';

export class DesktopHost {
  active?:{runId:string;chatId:string;target:{tabId:string};controller:AbortController;effectTicket?:EffectTicket};
  permission?:{id:string;scope:string;detail:string;resolve:(choice:string)=>void};
  private grants=new Map<string,Set<string>>();
  private tools:BrowserTools;
  constructor(private tabs:Tabs,private changed:()=>void,private waiting:(runId:string,waiting:boolean)=>void,private mcpEnabled:(id:string)=>boolean,
    private downloads?:PngDownloads,private packages:readonly BuiltinSkillPackage[]=builtinPackages,private isFullAccess:()=>boolean=()=>false,private screenshotDirectory?:string,private images?:ChatImages,private toolResults?:ToolResults){this.tools=new BrowserTools(tabs,screenshotDirectory);}
  register(args:any){
    if(this.active)throw new Error('请先停止正在执行的任务');
    if(typeof args.runId!=='string'||typeof args.chatId!=='string'||typeof args.tabId!=='string')throw new Error('无效任务注册');
    this.tabs.get(args.tabId);
    this.active={runId:args.runId,chatId:args.chatId,target:{tabId:args.tabId},controller:new AbortController()};return true;
  }
  private get(runId:string){if(!this.active||this.active.runId!==runId)throw new Error('任务已失效');return this.active;}
  cancel(runId:string){const active=this.get(runId);active.controller.abort();this.permission?.resolve('deny');return true;}
  finish(runId:string){if(this.active?.runId===runId){this.cancel(runId);this.active=undefined;this.permission=undefined;this.changed();}return true;}
  reset(){if(this.active)this.finish(this.active.runId);this.grants.clear();this.permission=undefined;void this.tools.clearImages();this.tools=new BrowserTools(this.tabs,this.screenshotDirectory);this.changed();}
  clearImages(){return this.tools.clearImages();}
  forget(tabId:string){this.tools.forget(tabId);}
  revokeMcp(id:string){
    for(const grants of this.grants.values()){
      grants.delete('mcp:'+id);
      for(const scope of grants)if(scope.startsWith(effectScopePrefix(id)))grants.delete(scope);
    }
    if(this.active?.effectTicket?.server===id)delete this.active.effectTicket;
    if(this.permission&&(this.permission.scope==='mcp:'+id||this.permission.scope.startsWith(effectScopePrefix(id))))this.permission.resolve('deny');
  }
  answer(id:string,choice:string){if(!this.permission||this.permission.id!==id)throw new Error('授权请求已失效');if(!['once','session','deny'].includes(choice))throw new Error('无效授权');this.permission.resolve(choice);return true;}
  grantPending(){if(this.permission)this.permission.resolve('once');}
  private async authorize(runId:string,scope:string,detail:string){
    const active=this.get(runId),signal=active.controller.signal;signal.throwIfAborted();
    if(this.isFullAccess())return true;
    if(this.grants.get(active.chatId)?.has(scope))return true;
    if(this.permission)throw new Error('已有待确认操作');
    this.waiting(runId,true);
    try{
      const choice=await new Promise<string>(resolve=>{
        const abort=()=>resolve('deny');signal.addEventListener('abort',abort,{once:true});
        this.permission={id:randomUUID(),scope,detail,resolve:value=>{signal.removeEventListener('abort',abort);resolve(value);}};this.changed();
      });
      signal.throwIfAborted();
      if(choice==='deny')throw new Error('用户拒绝此次操作');
      if(choice==='session'){if(!this.grants.has(active.chatId))this.grants.set(active.chatId,new Set());this.grants.get(active.chatId)!.add(scope);}
      return true;
    }finally{this.permission=undefined;this.waiting(runId,false);this.changed();}
  }
  private effect(server:unknown,tool:unknown):PngToolEffect{
    if(typeof server!=='string'||typeof tool!=='string'||!this.mcpEnabled(server))throw new Error('MCP 服务未启用');
    const effects=this.packages.find(pkg=>pkg.id===server)?.service.effects;
    if(!effects||!Object.hasOwn(effects,tool))throw new Error('工具未注册桌面操作');
    return effects[tool];
  }
  async execute(method:string,args:any):Promise<any>{
    if(method==='run.register')return this.register(args);
    if(method==='run.cancel')return this.cancel(args.runId);
    if(method==='run.end')return this.finish(args.runId);
    const active=this.get(args.runId);active.controller.signal.throwIfAborted();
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
    if(method==='browser.run'){
      if(typeof args.name!=='string'||!args.args||typeof args.args!=='object'||Array.isArray(args.args))throw new Error('无效网页工具参数');
      if(args.name==='readImage'){
        if(!this.images)throw new Error('图片功能未配置');
        const source=args.args.source;
        if(Object.keys(args.args).some(key=>key!=='source')||!source||typeof source!=='object'||Array.isArray(source))throw new Error('无效图片来源');
        let result;
        if(source.type==='attachment'&&Object.keys(source).every(key=>key==='type'||key==='id'))result=await this.images.image(active.chatId,source.id);
        else if(source.type==='file'&&Object.keys(source).every(key=>key==='type'||key==='path'))result=await this.images.local(active.chatId,source.path,(scope,detail)=>this.authorize(args.runId,scope,detail).then(()=>{}),active.controller.signal);
        else throw new Error('图片来源必须是附件 ID 或本地绝对路径');
        active.controller.signal.throwIfAborted();return {result,tabId:active.target.tabId};
      }
      const result=await this.tools.run(args.name,args.args,active.target,(scope,detail)=>this.authorize(args.runId,scope,detail).then(()=>{}),active.controller.signal,{resolveAttachment:async id=>{
        if(!this.images)throw Object.assign(new Error('当前聊天附件不可用'),{code:'ATTACHMENT_NOT_FOUND',path:'source.id'});
        return this.images.original(active.chatId,id);
      }});
      this.changed();return {result,tabId:active.target.tabId};
    }
    if(method==='authorization.request'){
      if(typeof args.scope!=='string'||!args.scope.startsWith('mcp:')||!this.mcpEnabled(args.scope.slice(4)))throw new Error('MCP 服务未启用');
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
