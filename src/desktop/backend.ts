import {spawn, type ChildProcessWithoutNullStreams} from 'node:child_process';
import {existsSync} from 'node:fs';
import path from 'node:path';
import {randomUUID} from 'node:crypto';
import {builtinSkillRecords} from './builtin-packages.js';

export const PROTOCOL_VERSION=2;
const MAX_FRAME=16*1024*1024;
const emptyState=()=>({mcp:[],builtinSkills:[],running:null});
export class BackendBridge {
  state:any=emptyState();
  status:'starting'|'ready'|'failed'|'stopped'='stopped';
  message='';
  child?:ChildProcessWithoutNullStreams;
  private pending=new Map<string,{resolve:(value:any)=>void;reject:(error:Error)=>void;timer:NodeJS.Timeout}>();
  private generation=0;
  private writes=Promise.resolve();
  private starting?:Promise<void>;
  constructor(private options:{root:string;profile:string;packaged:boolean;resources:string;tools:any[];host:(method:string,args:any)=>Promise<any>;event:(event:any)=>void;changed:()=>void;command?:string[];restoreMcp?:boolean;config?:()=>any}){}
  updateTools(tools:any[]){this.options.tools=tools;}
  private change(status:typeof this.status,message=''){this.status=status;this.message=message;this.options.changed();}
  private fail(message:string,generation:number){
    if(generation!==this.generation)return;
    for(const pending of this.pending.values()){clearTimeout(pending.timer);pending.reject(new Error(message));}this.pending.clear();
    this.state.running=null;
    this.change('failed',message);
  }
  start():Promise<void>{
    if(this.status==='ready')return Promise.resolve();
    if(this.starting)return this.starting;
    this.starting=this.launch().finally(()=>{this.starting=undefined;});return this.starting;
  }
  private async launch(){
    await this.stop();
    const generation=++this.generation;
    this.change('starting','AI 后端正在启动');
    const {root,packaged,resources}=this.options;
    const command=this.options.command??(packaged
      ?[path.join(resources,'backend','dv-agent-ai.exe')]
      :[process.env.DV_AGENT_PYTHON||path.join(root,'.venv','Scripts','python.exe'),'-u','-m','dv_agent']);
    if(!existsSync(command[0])){this.fail('AI 运行环境缺失，请运行 npm run backend:setup 或重新安装应用',generation);throw new Error(this.message);}
    const env:NodeJS.ProcessEnv={...process.env,PYTHONPATH:path.join(root,'packages','ai'),PYTHONIOENCODING:'utf-8',PYTHONUNBUFFERED:'1'};
    delete env.ELECTRON_RUN_AS_NODE;delete env.DV_AGENT_MODEL_INPUT;
    const child=this.child=spawn(command[0],command.slice(1),{cwd:path.dirname(this.options.profile),env,stdio:'pipe',windowsHide:true});
    this.writes=Promise.resolve();let buffer='';let inFlight=0;
    child.stdout.setEncoding('utf8');
    child.stdout.on('data',(chunk:string)=>{
      if(generation!==this.generation)return;
      buffer+=chunk;
      let index;
      while((index=buffer.indexOf('\n'))!==-1){
        const line=buffer.slice(0,index);buffer=buffer.slice(index+1);
        try {
          if(Buffer.byteLength(line)>MAX_FRAME)throw new Error();
          const message=JSON.parse(line);
          if(message.v!==PROTOCOL_VERSION||!['request','response','event'].includes(message.type))throw new Error();
          if(message.type==='response'){
            const pending=this.pending.get(message.id);if(!pending)continue;
            this.pending.delete(message.id);clearTimeout(pending.timer);
            message.error?pending.reject(new Error(String(message.error.message||'AI 后端操作失败'))):pending.resolve(message.result);
          }else if(message.type==='event'){
            if(message.event==='state')this.state={...emptyState(),...message.state};
            this.options.event({...message,type:message.event});
          }else{
            if(typeof message.id!=='string'||typeof message.method!=='string'||++inFlight>128)throw new Error();
            void this.respond(message,generation).finally(()=>inFlight--);
          }
        }catch{this.fail('AI 通信协议无效，请重新连接后端',generation);child.kill();return;}
      }
      if(Buffer.byteLength(buffer)>MAX_FRAME){this.fail('AI 通信消息过大',generation);child.kill();}
    });
    // Keep protocol diagnostics separate, and never forward third-party stderr to the UI.
    child.stderr.on('data',()=>{});
    child.stdin.on('error',()=>this.fail('AI 后端连接已断开',generation));
    child.on('error',()=>this.fail('无法启动 AI 后端，请检查运行环境',generation));
    child.on('exit',()=>{if(generation===this.generation&&this.status!=='stopped')this.fail('AI 后端已退出，任务已中断，请重新连接',generation);});
    try {
      const builtinSkills=builtinSkillRecords(this.options.profile);
      const result=await this.request('initialize',{protocol:PROTOCOL_VERSION,config:this.options.config?.()??{models:[],skills:[],mcp:[]},browserTools:this.options.tools,restoreMcp:this.options.restoreMcp??true,builtinSkills},15000);
      if(result.protocol!==PROTOCOL_VERSION)throw new Error('AI 通信协议版本不匹配');
      this.state=result.state;this.change('ready');
    }catch(error){this.fail(error instanceof Error?error.message:'AI 后端初始化失败',generation);child.kill();throw error;}
  }
  private send(message:any){
    const frame=JSON.stringify({v:PROTOCOL_VERSION,...message})+'\n';
    if(Buffer.byteLength(frame)>MAX_FRAME)return Promise.reject(new Error('通信消息超过大小限制'));
    const child=this.child;
    const operation=this.writes.catch(()=>{}).then(()=>new Promise<void>((resolve,reject)=>{
      if(!child||child!==this.child||child.stdin.destroyed)return reject(new Error('AI 后端未连接'));
      child.stdin.write(frame,'utf8',error=>error?reject(new Error('AI 后端写入失败')):resolve());
    }));
    this.writes=operation;return operation;
  }
  request(method:string,params:any={},timeout=30000):Promise<any>{
    if(!this.child||this.child.exitCode!==null||this.child.signalCode!==null)return Promise.reject(new Error('AI 后端未连接'));
    if(this.pending.size>=128)return Promise.reject(new Error('AI 请求过多，请稍后重试'));
    const id='desktop:'+randomUUID();
    return new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>{this.pending.delete(id);reject(new Error('AI 后端请求超时；已发出的操作结果可能未知'));},timeout);
      this.pending.set(id,{resolve,reject,timer});
      void this.send({type:'request',id,method,params}).catch(error=>{clearTimeout(timer);this.pending.delete(id);reject(error);});
    });
  }
  private async respond(message:any,generation:number){
    try{
      if(!message.params||typeof message.params!=='object'||Array.isArray(message.params))throw new Error('无效参数');
      if(generation!==this.generation)throw new Error('后端连接已失效');
      const result=await this.options.host(message.method,message.params);
      if(generation===this.generation)await this.send({type:'response',id:message.id,result});
    }catch(error){
      const source=error as any;
      const data:Record<string,unknown>={};
      for(const key of ['executionStarted','executionState','invocationStatus','effectCertainty','rolledBack','trustedReadOnly','readOnlyProbeReason','readOnlyProbeDetail','readOnlyProbeMs','readOnlyProbeObservationMs','readOnlyProbeMutationCount','effectState','tabId','durationMs','stage','diagnosticStage']){
        if(source?.[key]!==undefined)data[key]=source[key];
      }
      if(generation===this.generation)await this.send({type:'response',id:message.id,error:{code:typeof source?.code==='string'?source.code:'HOST_ERROR',message:error instanceof Error?error.message:'桌面操作失败',...(Object.keys(data).length?{data}:{})}}).catch(()=>{});
    }
  }
  private stopping?:Promise<void>;
  async stop(){
    if(this.stopping)return this.stopping;
    this.stopping=(async()=>{
      const child=this.child;if(!child)return;
      this.change('stopped');
      try{if(child.exitCode===null&&child.signalCode===null)await this.request('shutdown',{},4000);}catch{}
      ++this.generation;
      for(const pending of this.pending.values()){clearTimeout(pending.timer);pending.reject(new Error('AI 后端已停止'));}this.pending.clear();
      child.stdin.end();
      if(child.exitCode===null&&child.signalCode===null){
        await new Promise<void>(resolve=>{const timer=setTimeout(resolve,500);child.once('exit',()=>{clearTimeout(timer);resolve();});});
        if(child.exitCode===null&&child.signalCode===null&&child.pid){
          if(process.platform==='win32')await new Promise<void>(resolve=>{const killer=spawn('taskkill',['/PID',String(child.pid),'/T','/F'],{windowsHide:true,stdio:'ignore'});killer.once('exit',()=>resolve());killer.once('error',()=>{child.kill();resolve();});});
          else child.kill('SIGKILL');
        }
      }
      if(this.child===child)this.child=undefined;
    })().finally(()=>{this.stopping=undefined;});
    return this.stopping;
  }
}
