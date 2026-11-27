import {randomUUID} from 'node:crypto';
import {BrowserTools} from './browser-tools.js';
import type {Tabs} from './tabs.js';

export class DesktopHost {
  active?:{runId:string;chatId:string;target:{tabId:string};controller:AbortController};
  permission?:{id:string;scope:string;detail:string;resolve:(choice:string)=>void};
  private grants=new Map<string,Set<string>>();
  private tools:BrowserTools;
  constructor(private tabs:Tabs,private changed:()=>void,private waiting:(runId:string,waiting:boolean)=>void,private mcpEnabled:(id:string)=>boolean){this.tools=new BrowserTools(tabs);}
  register(args:any){
    if(this.active)throw new Error('请先停止正在执行的任务');
    if(typeof args.runId!=='string'||typeof args.chatId!=='string'||typeof args.tabId!=='string')throw new Error('无效任务注册');
    this.tabs.get(args.tabId);
    this.active={runId:args.runId,chatId:args.chatId,target:{tabId:args.tabId},controller:new AbortController()};return true;
  }
  private get(runId:string){if(!this.active||this.active.runId!==runId)throw new Error('任务已失效');return this.active;}
  cancel(runId:string){const active=this.get(runId);active.controller.abort();this.permission?.resolve('deny');return true;}
  finish(runId:string){if(this.active?.runId===runId){this.cancel(runId);this.active=undefined;this.permission=undefined;this.changed();}return true;}
  reset(){if(this.active)this.finish(this.active.runId);this.grants.clear();this.permission=undefined;this.tools=new BrowserTools(this.tabs);this.changed();}
  forget(tabId:string){this.tools.forget(tabId);}
  revokeMcp(id:string){for(const grants of this.grants.values())grants.delete('mcp:'+id);}
  answer(id:string,choice:string){if(!this.permission||this.permission.id!==id)throw new Error('授权请求已失效');if(!['once','session','deny'].includes(choice))throw new Error('无效授权');this.permission.resolve(choice);return true;}
  private async authorize(runId:string,scope:string,detail:string){
    const active=this.get(runId),signal=active.controller.signal;signal.throwIfAborted();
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
  async execute(method:string,args:any):Promise<any>{
    if(method==='run.register')return this.register(args);
    if(method==='run.cancel')return this.cancel(args.runId);
    if(method==='run.end')return this.finish(args.runId);
    const active=this.get(args.runId);active.controller.signal.throwIfAborted();
    if(method==='browser.run'){
      if(typeof args.name!=='string'||!args.args||typeof args.args!=='object'||Array.isArray(args.args))throw new Error('无效网页工具参数');
      const result=await this.tools.run(args.name,args.args,active.target,(scope,detail)=>this.authorize(args.runId,scope,detail).then(()=>{}),active.controller.signal);
      this.changed();return {result,tabId:active.target.tabId};
    }
    if(method==='authorization.request'){
      if(typeof args.scope!=='string'||!args.scope.startsWith('mcp:')||!this.mcpEnabled(args.scope.slice(4)))throw new Error('MCP 服务未启用');
      return this.authorize(args.runId,args.scope,String(args.detail??'').slice(0,4000));
    }
    throw new Error('不支持的桌面能力');
  }
}
