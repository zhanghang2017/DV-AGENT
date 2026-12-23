import {readFile,mkdir,rm} from 'node:fs/promises';
import {Worker} from 'node:worker_threads';
import {createHash} from 'node:crypto';
import path from 'node:path';
import {FILE_NAMES,decodeFiles,validateData,emptyData,migrateImageToolLimit,type DataFiles,type Data} from './data-validation.js';
export type {Data} from './data-validation.js';
export const clone=<T>(value:T):T=>structuredClone(value);
export const now=()=>Date.now();
export const activeStatuses=['pending','running','waiting_permission','waiting_user'];
export interface Credentials {encrypt(value:string):Promise<string>;decrypt(value:string):Promise<string>}
export function hasUncertainEffect(trace:any){
  if(trace.tracksUncertainEffects===false||trace.classification==='readonly'||trace.effectCertainty==='not_applied'||trace.resultState==='none')return false;
  if(trace.executionPhase==='committed'||trace.resultState==='applied')return false;
  return trace.resultState==='unknown'||trace.effectCertainty==='unknown'||
    ['running','timeout','interrupted'].includes(trace.invocationStatus)||['超时、结果未知','已中断'].includes(trace.status);
}
export function repair(data:Data){
  for(const run of data.runs)if(activeStatuses.includes(run.status)){
    delete run.pendingInteraction;
    delete run.handoffQueued;
    Object.assign(run,{status:'interrupted',error:'上次运行中断',updated:now()});
    for(const request of run.modelRequests??[])if(request.invocationStatus==='running')Object.assign(request,{invocationStatus:'interrupted',resultState:'unknown'});
    const messages=data.chats.find(chat=>chat.id===run.chatId)?.messages??[];
    const message=Number.isInteger(run.messageStartIndex)?messages.slice(run.messageStartIndex).reverse().find((value:any)=>value.role==='assistant'&&value.content):messages[run.answerMessageIndex];
    if(message?.role==='assistant'&&message.content&&Number.isFinite(run.timing?.elapsedMs))
      message.responseTiming={runId:run.runId,elapsedMs:run.timing.elapsedMs,status:'interrupted'};
  }
  for(const chat of data.chats){
    for(const message of chat.messages)if(message.reasoningStatus==='thinking')message.reasoningStatus='interrupted';
    for(let i=0;i<chat.messages.length;i++){
      const calls=chat.messages[i].tool_calls??[];if(!calls.length)continue;
      let end=i+1;const found=new Set();
      while(chat.messages[end]?.role==='tool'){found.add(chat.messages[end].tool_call_id);end++;}
      const run=data.runs.find(item=>item.runId===chat.messages[i].runId&&item.chatId===chat.id);
      for(const call of calls)if(!found.has(call.id)){
        const trace=chat.traces.find((item:any)=>item.id===call.id&&item.runId===run?.runId);
        let error='上次运行已中断，结果未知，请读取页面核实，勿直接重试写入操作';
        if(!trace&&run?.undispatchedCallIds?.includes(call.id))error='已停止，未执行';
        else if(trace?.executionPhase==='committed')error='已中断，产物已写入';
        else if(trace?.classification==='readonly'||trace?.effectCertainty==='not_applied')error='读取或执行已中断';
        chat.messages.splice(end++,0,{role:'tool',tool_call_id:call.id,content:JSON.stringify({error})});
      }
      i=end-1;
    }
    for(const trace of chat.traces)if(trace.status==='执行中'){
      const resultState=trace.executionPhase==='committed'?'applied':trace.classification==='readonly'?'none':'unknown';
      const detail=resultState==='applied'?'连接中断，产物已写入':resultState==='none'?'读取已中断':'连接中断，结果未知';
      Object.assign(trace,{status:'已中断',invocationStatus:'interrupted',resultState,detail});
    }
  }
}
export class Repository {
  private worker?:Worker;
  private sequence=0;
  private pending=new Map<number,{resolve:(value:any)=>void;reject:(error:Error)=>void}>();
  private configuration=emptyData();
  private queue:Promise<unknown>=Promise.resolve();
  private failure?:Error;
  onFailure:(error:Error)=>void=()=>{};
  private closing=false;
  constructor(readonly directory:string,readonly credentials:Credentials,private prepareRuntime:(config:any)=>any=value=>value,private readonly defaultModelsPath?:string,private readonly envFallback=false){}
  private envModelKey(id:string,allowShared=true){
    const suffix=(value:string)=>value.toUpperCase().replace(/[^A-Z0-9]/g,'_');
    const key=suffix(id);
    const ambiguous=this.configuration.settings.models.some(model=>model.id!==id&&suffix(model.id)===key);
    const specific=ambiguous?undefined:process.env['DV_AGENT_MODEL_KEY_'+key];
    return (specific||(allowShared?process.env.DV_AGENT_API_KEY:'')||'').trim();
  }
  private failed(error:Error){this.failure=error;for(const p of this.pending.values())p.reject(error);this.pending.clear();if(!this.closing)this.onFailure(error);}
  call(method:string,args:any={}):Promise<any>{
    if(this.failure)return Promise.reject(this.failure);
    if(!this.worker)return Promise.reject(new Error('数据库尚未打开'));
    const id=++this.sequence;return new Promise((resolve,reject)=>{this.pending.set(id,{resolve,reject});this.worker!.postMessage({id,method,args});});
  }
  async load(){
    await mkdir(this.directory,{recursive:true});
    this.worker=new Worker(path.join(__dirname,'storage-worker.js'),{workerData:{file:path.join(this.directory,'dv-agent.sqlite')}});
    this.worker.on('message',message=>{const request=this.pending.get(message.id);if(!request)return;this.pending.delete(message.id);if(message.error)request.reject(new Error(message.error));else request.resolve(message.result);});
    this.worker.on('error',()=>{if(!this.closing)this.failed(new Error('数据库进程异常退出，请重启应用'));});
    this.worker.on('exit',()=>{if(!this.closing)this.failed(new Error('数据库已关闭，请重启应用'));});
    try{
      const {initialized,credentialStorageVersion}=await this.call('open');
      if(!initialized)await this.migrate();
      else if(credentialStorageVersion<2){
        const data:Data=await this.call('config');
        if(credentialStorageVersion===1){
          // Version 1 stored only model keys and the built-in Figma token as plaintext.
          for(const [key,value] of Object.entries(data.secrets)){
            const plaintext=key.startsWith('model:')||key==='mcp:builtin-figma'&&data.settings.mcp.some(server=>server.id==='builtin-figma'&&server.type==='builtin'&&server.provider==='figma');
            if(value&&plaintext)data.secrets[key]=await this.credentials.encrypt(value);
          }
        }
        validateData(data);
        await this.call('migrateCredentials',data);
      }
      await this.cleanup();await this.call('recover');this.configuration=await this.call('config');
      if(migrateImageToolLimit(this.configuration.settings.toolLimits))await this.call('saveConfig',this.configuration);
    }catch(error){await this.worker.terminate();this.worker=undefined;throw error;}
  }
  private async migrate(){
    const sources=new Map<string,Buffer>();
    for(const name of [...FILE_NAMES,'tabs.json','checkpoint.json',...FILE_NAMES.map(n=>n+'.tmp'),'tabs.json.tmp','checkpoint.json.tmp']){
      try{sources.set(name,await readFile(path.join(this.directory,name)));}catch(error:any){if(error.code!=='ENOENT')throw error;}
    }
    const read=(name:string,fallback:any)=>{const raw=sources.get(name);if(!raw)return clone(fallback);try{return JSON.parse(raw.toString('utf8').replace(/^\uFEFF/,''));}catch{throw new Error(`${name} 无法读取；原文件已保留`);}};
    const journal=read('checkpoint.json',null),files={} as DataFiles;
    if(journal){const names=Object.keys(journal.files??{});if(![1,2].includes(journal.version)||!names.length||names.some(n=>!FILE_NAMES.includes(n as any))||journal.version===1&&names.length!==3)throw new Error('检查点日志无效；原文件已保留');}
    const defaults:DataFiles={'models.json':[],'browser-v2.json':{},'runs.json':{version:1,runs:[]}};
    if(!sources.has('models.json')&&!(journal&&'models.json' in journal.files)&&this.defaultModelsPath){
      try{defaults['models.json']=JSON.parse((await readFile(this.defaultModelsPath,'utf8')).replace(/^\uFEFF/,''));}catch(error:any){if(error.code!=='ENOENT')throw error;}
    }
    for(const name of FILE_NAMES)files[name]=journal&&name in journal.files?journal.files[name]:read(name,defaults[name]);
    const data=decodeFiles(files,true),tabs=read('tabs.json',{urls:[],active:0});
    if(!tabs||!Array.isArray(tabs.urls)||!tabs.urls.every((v:any)=>typeof v==='string')||!Number.isInteger(tabs.active))throw new Error('标签恢复数据无效；原文件已保留');
    for(let i=0;i<files['models.json'].length;i++){const entry=files['models.json'][i];if('key' in entry){const key='model:'+data.settings.models[i].id;if(entry.key)data.secrets[key]=await this.credentials.encrypt(entry.key);else delete data.secrets[key];}}
    validateData(data);
    const cleanup=[...sources].map(([name,raw])=>({name,hash:createHash('sha256').update(raw).digest('hex')}));
    await this.call('initialize',{data,tabs,cleanup});
  }
  private async cleanup(){
    const entries=await this.call('cleanup');
    const allowed=new Set([...FILE_NAMES,'tabs.json','checkpoint.json',...FILE_NAMES.map(n=>n+'.tmp'),'tabs.json.tmp','checkpoint.json.tmp']);
    // Validate every remaining source before deleting any of them.
    for(const {name,hash} of entries){if(!allowed.has(name))throw new Error('无效迁移清理路径');try{const raw=await readFile(path.join(this.directory,name));if(createHash('sha256').update(raw).digest('hex')!==hash)throw new Error('迁移源文件已改变，已停止删除');}catch(error:any){if(error.code!=='ENOENT')throw error;}}
    for(const {name} of entries)await rm(path.join(this.directory,name),{force:true});
    if(entries.length)await this.call('cleanupDone');
  }
  publicSettings(){const settings=clone(this.configuration.settings);for(const m of settings.models)m.hasKey=!!this.configuration.secrets['model:'+m.id]||(this.envFallback&&!!this.envModelKey(m.id));for(const c of settings.mcp)c.hasSecrets=!!this.configuration.secrets['mcp:'+c.id];return settings;}
  runtimeConfig(){const {models,skills,mcp,toolLimits,executionLimits}=this.configuration.settings;return this.prepareRuntime(clone({models,skills,mcp,toolLimits:toolLimits??{},executionLimits}));}
  editConfig<T>(edit:(data:Data)=>T|Promise<T>):Promise<T>{
    const operation=this.queue.catch(()=>{}).then(async()=>{const data=clone(this.configuration),result=await edit(data);
      validateData(data);
      await this.call('saveConfig',data);this.configuration=data;return result;
    });this.queue=operation;return operation;
  }
  async secret(kind:'model'|'mcp',id:string,{allowSharedModelKey=true}={}){
    const value=this.configuration.secrets[kind+':'+id];
    if(value)return this.credentials.decrypt(value);
    if(kind==='model'&&this.envFallback)return this.envModelKey(id,allowSharedModelKey);
    return '';
  }
  chat(id:string){return this.call('chat',{id});}
  run(id:string){return this.call('run',{id});}
  listChats(args:any={}){return this.call('chatList',args);}
  listRuns(args:any={}){return this.call('runList',args);}
  startRun(args:any){const operation=this.queue.catch(()=>{}).then(async()=>{const value=await this.call('start',args);this.configuration.settings.selectedModel=args.modelId;return value;});this.queue=operation;return operation;}
  checkpoint(args:any){const data=emptyData();data.chats=[args.chat];data.runs=[args.run];validateData(data);return this.call('checkpoint',args);}
  async flush(){await this.queue.catch(()=>{});}
  async close(){await this.flush();this.closing=true;if(this.worker&&!this.failure){await this.call('close');await this.worker.terminate();}this.worker=undefined;}
}
