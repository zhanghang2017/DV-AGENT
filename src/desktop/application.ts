import {randomUUID} from 'node:crypto';
import path from 'node:path';
import {BackendBridge} from './backend.js';
import {Repository,clone,now,activeStatuses} from './repository.js';
import {normalizeModels,normalizeExecutionLimits} from './data-validation.js';
import {FILESYSTEM_ID,filesystemDirectory} from './filesystem.js';
import {builtinServiceDetails,builtinSkillRecords,installedSkillDirectory,packageById} from './builtin-packages.js';
import {copyImportedSkill,installBuiltinSkills,migrateImportedSkills,removeImportedSkill,sameSkillSource} from './skills.js';
import {ChatImages,MAX_CHAT_IMAGES} from './chat-images.js';
import type {ToolResults} from './tool-results.js';
import type {ArtifactsStore} from './artifacts.js';

export class DesktopApplication {
  private actives=new Map<string,{runId:string;chatId:string;modelId:string;tabId:string;sequence:number}>();
  private startPending=0;
  private compacting=false;
  get active():{runId:string;chatId:string;modelId:string;sequence:number}|undefined{return this.actives.values().next().value;}
  set active(value:{runId:string;chatId:string;modelId:string;tabId?:string;sequence:number}|undefined){
    this.actives.clear();
    if(value)this.actives.set(value.runId,{runId:value.runId,chatId:value.chatId,modelId:value.modelId,tabId:value.tabId??'',sequence:value.sequence});
  }
  private streams=new Map<string,any>();
  private pendingStreams=new Map<string,any>();
  private streamTimers=new Map<string,NodeJS.Timeout>();
  private streamError='';
  private completed=new Map<string,number>();
  private interrupting?:Promise<void>;
  private checkpoints:Promise<unknown>=Promise.resolve();
  private endingRuns=new Set<string>();
  private stateEndedRuns=new Set<string>();
  private liveTimings=new Map<string,{runId:string;elapsedMs:number;anchor:number;status:string}>();
  private starting?:Promise<void>;
  private incompleteBuiltinSkills=new Set<string>();
  private skillMigrationIssues:Record<string,string>={};
  profileId='';
  incognito=false;
  private incognitoChats=new Map<string,any>();
  private incognitoRuns=new Map<string,any>();
  private incognitoActiveChat='';
  setProfileContext(profileId:string,incognito=false){
    this.profileId=profileId;
    this.incognito=!!incognito;
    this.changed();
  }
  async clearIncognito(){
    const ids=[...this.incognitoChats.keys()];
    this.incognitoChats.clear();
    this.incognitoRuns.clear();
    this.incognitoActiveChat='';
    for(const id of ids){
      await this.images?.removeChat(id).catch(()=>{});
      await this.toolResults?.removeChat(id).catch(()=>{});
      await this.artifacts?.removeChat(id).catch(()=>{});
    }
  }
  constructor(readonly repository:Repository,readonly backend:BackendBridge,private changed:()=>void,private reset:()=>void,
    private mcpChanged:(id:string)=>void=()=>{},private builtinSkillRoot=path.join(__dirname,'../defaults/skills'),private images?:ChatImages,private toolResults?:ToolResults,private finishHostRun:(runId:string)=>void=()=>{},private artifacts?:ArtifactsStore,private openArtifact?:(file:string)=>Promise<string>,private revealArtifact?:(file:string)=>void,private saveArtifact?:(file:string)=>Promise<boolean>){}
  async snapshot(){
    const settings=this.repository.publicSettings();
    settings.mcp=settings.mcp.map(server=>({...server,package:server.type==='builtin'?builtinServiceDetails(server.id):undefined}));
    const loaded=this.backend.state.builtinSkills??[];
    const builtinSkills=builtinSkillRecords(this.repository.directory).map(({id,name,command,serviceId,requiresCredentials})=>{
      const skill=loaded.find((item:any)=>item.id===id)??{id,name,command,serviceId,requiresCredentials,error:'未加载'};
      return this.incompleteBuiltinSkills.has(id)?{...skill,error:'无法完整安装技能包'}:skill;
    });
    const runs=(await Promise.all([...this.actives.values()].map(a=>this.incognito?this.incognitoRuns.get(a.runId):this.repository.run(a.runId)))).filter(Boolean);
    for(const r of runs){
      const timing=this.liveTimings.get(r.runId);
      if(timing)r.timing={elapsedMs:Math.floor(timing.elapsedMs+(['pending','running'].includes(timing.status)?Math.max(0,performance.now()-timing.anchor):0)),sampledAt:Date.now()};
    }
    return {settings,builtinSkills,skillMigrationIssues:this.skillMigrationIssues,mcp:this.backend.state.mcp??[],
      running:runs[0]??null,activeChat:this.incognito?this.incognitoActiveChat:await this.repository.call('selection')};
  }
  async activeRunsSnapshot(){
    const runs=(await Promise.all([...this.actives.values()].map(a=>this.incognito?this.incognitoRuns.get(a.runId):this.repository.run(a.runId)))).filter(Boolean);
    for(const r of runs){
      const timing=this.liveTimings.get(r.runId);
      if(timing)r.timing={elapsedMs:Math.floor(timing.elapsedMs+(['pending','running'].includes(timing.status)?Math.max(0,performance.now()-timing.anchor):0)),sampledAt:Date.now()};
    }
    return runs;
  }
  async chatPage(args:any){
    if(this.incognito){
      const c=this.incognitoChats.get(args.id);
      if(!c)return null;
      const stream=this.streams.get(c.id);
      const msgs=(c.messages??[]).map((m:any,i:number)=>({...m,_id:`inc:${c.id}:${i}`,_position:i}));
      const traces=(c.traces??[]).map((t:any,i:number)=>({...t,_id:`inct:${c.id}:${i}`,_position:i}));
      if(stream?.chatId===c.id&&args.messageBefore===undefined){
        const item=msgs.find((m:any)=>m._position===stream.messageIndex);
        const fields={runId:stream.runId,content:stream.content,...(Number.isFinite(stream.reasoningElapsedMs)?{reasoningElapsedMs:stream.reasoningElapsedMs}:{}),...(typeof stream.reasoning==='string'?{reasoning:stream.reasoning}:{}),...(stream.reasoningStatus?{reasoningStatus:stream.reasoningStatus}:{})};
        if(item)Object.assign(item,fields);
        else msgs.push({role:'assistant',...fields,_id:`stream:${stream.runId}:${stream.messageIndex}`,_position:stream.messageIndex});
      }
      return {...c,messages:{items:msgs,nextCursor:null},traces:{items:traces,nextCursor:null},linkedTraces:[],turnRuns:[...this.incognitoRuns.values()].filter(r=>r.chatId===c.id).map(r=>({runId:r.runId,chatId:r.chatId,status:r.status,timing:r.timing,answerMessageIndex:r.answerMessageIndex,artifacts:r.artifacts,deliverySummary:r.deliverySummary})),...(stream?.chatId===c.id&&args.messageBefore===undefined?{streaming:{runId:stream.runId,messageIndex:stream.messageIndex,...(stream.phase?{phase:stream.phase}:{}),...(stream.modelRequestId?{modelRequestId:stream.modelRequestId}:{})}}:{})};
    }
    const value=await this.repository.call('chatPage',args),stream=value?this.streams.get(value.id):undefined;
    if(value){
      const execution=await this.repository.call('latestExecution',{chatId:value.id});
      if(execution)value.execution={runId:execution.runId,status:execution.status,stopReason:execution.stopReason,metrics:execution.metrics,taskState:execution.taskState,modelRequests:execution.modelRequests,executionLimits:execution.executionLimits};
    }
    if(value&&stream?.chatId===value.id&&args.messageBefore===undefined){
      const item=value.messages.items.find((m:any)=>m._position===stream.messageIndex);
      const fields={runId:stream.runId,content:stream.content,...(Number.isFinite(stream.reasoningElapsedMs)?{reasoningElapsedMs:stream.reasoningElapsedMs}:{}),...(typeof stream.reasoning==='string'?{reasoning:stream.reasoning}:{}),...(stream.reasoningStatus?{reasoningStatus:stream.reasoningStatus}:{})};
      if(item)Object.assign(item,fields);
      else value.messages.items.push({role:'assistant',...fields,_id:`stream:${stream.runId}:${stream.messageIndex}`,_position:stream.messageIndex});
      value.streaming={runId:stream.runId,messageIndex:stream.messageIndex,...(stream.phase?{phase:stream.phase}:{}),...(stream.modelRequestId?{modelRequestId:stream.modelRequestId}:{})};
    }
    return value;
  }

  get status(){return this.backend.status;}
  get busy(){return this.actives.size>0||this.startPending>0;}
  get message(){return this.streamError||this.backend.message;}
  get child(){return this.backend.child;}
  start(){
    return this.starting??=this.launch().finally(()=>{this.starting=undefined;});
  }
  private async launch(){
    await this.interrupting;await this.repository.flush();this.streamError='';
    this.incompleteBuiltinSkills=await installBuiltinSkills(this.repository.directory,this.builtinSkillRoot);
    this.skillMigrationIssues=await migrateImportedSkills(this.repository);
    await this.backend.start();
  }
  async stop(){await this.backend.stop();await this.interrupted();}
  private ready(){if(this.streamError)throw new Error(this.streamError);if(this.backend.status!=='ready')throw new Error(this.backend.message||'AI 后端尚未就绪');}
  private storageFailed(error:Error){this.streamError=error.message;this.reset();this.actives.clear();this.liveTimings.clear();this.changed();setTimeout(()=>{void this.stop().catch(()=>{});},0);}
  private idle(){if(this.actives.size>0||this.startPending>0)throw new Error('请先停止任务');}
  private async sync(reconnect:string[]=[]){if(this.backend.status==='ready')try{await this.backend.request('config.update',{config:this.repository.runtimeConfig(),reconnect});}catch{await this.backend.stop();await this.interrupted();throw new Error('配置已保存，但 AI 后端同步失败，请重新连接');}}
  private finishActive(runId:string){
    const a=this.actives.get(runId);
    if(!a)return;
    this.actives.delete(runId);
    this.liveTimings.delete(runId);
    if(this.streams.get(a.chatId)?.runId===runId)this.streams.delete(a.chatId);
    this.endingRuns.delete(runId);
    this.stateEndedRuns.delete(runId);
    this.changed();
  }
  async event(event:any){
    if(event.event==='state'){
      const backendRunIds=new Set<string>(Array.isArray(event.state?.runs)?event.state.runs.map((r:any)=>r.runId):event.state?.running?.runId?[event.state.running.runId]:[]);
      for(const runId of [...this.actives.keys()]){
        if(!backendRunIds.has(runId)){
          if(this.endingRuns.has(runId))this.finishActive(runId);
          else this.stateEndedRuns.add(runId);
        }
      }
      return;
    }
    if(event.event!=='delta'||typeof event.content!=='string')return;
    const active=this.actives.get(event.runId);
    if(!active||event.chatId!==active.chatId)return;
    const copy=clone(event);
    this.streams.set(active.chatId,copy);
    this.pendingStreams.set(active.runId,copy);
    if(!this.streamTimers.has(active.runId)){
      const runId=active.runId;
      this.streamTimers.set(runId,setTimeout(()=>{this.streamTimers.delete(runId);void this.flushStream(runId).catch(error=>this.storageFailed(error));},500));
    }
  }
  private async flushStream(runId?:string,force=false){
    const targets=runId?[runId]:[...new Set([...this.streamTimers.keys(),...this.pendingStreams.keys()])];
    for(const id of targets){
      const timer=this.streamTimers.get(id);
      if(timer){clearTimeout(timer);this.streamTimers.delete(id);}
      const stream=this.pendingStreams.get(id);this.pendingStreams.delete(id);
      if(stream&&(force||this.actives.has(id))){
        if(this.incognito){
          const c=this.incognitoChats.get(stream.chatId);
          if(c){
            const msg={role:'assistant',runId:stream.runId,content:stream.content,...(Number.isFinite(stream.reasoningElapsedMs)?{reasoningElapsedMs:stream.reasoningElapsedMs}:{}),...(typeof stream.reasoning==='string'?{reasoning:stream.reasoning}:{}),...(stream.reasoningStatus?{reasoningStatus:stream.reasoningStatus}:{})};
            c.messages[stream.messageIndex]=msg;
          }
        }else await this.repository.call('stream',stream);
      }
    }
  }
  interrupted():Promise<void>{
    if(this.interrupting)return this.interrupting;
    this.reset();const flushing=this.flushStream(undefined,true);this.streams.clear();this.actives.clear();this.liveTimings.clear();this.endingRuns.clear();this.stateEndedRuns.clear();
    this.interrupting=(async()=>{await flushing;if(!this.incognito)await this.repository.call('recover');this.changed();})().finally(()=>{this.interrupting=undefined;});
    return this.interrupting;
  }
  async host(method:string,args:any){
    if(method==='run.end'){
      if(this.actives.has(args.runId)){
        if(this.stateEndedRuns.has(args.runId))this.finishActive(args.runId);
        else this.endingRuns.add(args.runId);
      }
      return true;
    }
    if(method==='credential.model'){
      if(!this.repository.publicSettings().models.some(m=>m.id===args.id))throw new Error('模型不存在');
      return this.repository.secret('model',args.id);
    }
    if(method==='credential.mcp'){
      if(!this.repository.publicSettings().mcp.some(m=>m.id===args.id))throw new Error('MCP 配置不存在');
      return this.repository.secret('mcp',args.id);
    }
    if(method!=='run.checkpoint')throw new Error('未知数据操作');
    const operation=this.checkpoints.catch(()=>{}).then(()=>this.checkpoint(args));
    this.checkpoints=operation;return operation;
  }
  private async checkpoint(args:any){
    const a=this.actives.get(args.runId);
    if(!a){if(this.completed.get(args.runId)===args.sequence)return {sequence:args.sequence};throw new Error('任务已失效');}
    if(args.sequence===a.sequence)return {sequence:a.sequence};
    if(!Number.isInteger(args.sequence)||args.sequence!==a.sequence+1||args.chat?.id!==a.chatId||args.run?.runId!==a.runId||args.run?.chatId!==a.chatId||args.run?.modelId!==a.modelId||!Array.isArray(args.chat.messages)||!Array.isArray(args.chat.traces)||!['running','waiting_permission','waiting_user','succeeded','failed','cancelled'].includes(args.run.status))throw new Error('任务检查点无效或乱序');
    const timer=this.streamTimers.get(a.runId);if(timer){clearTimeout(timer);this.streamTimers.delete(a.runId);}
    this.pendingStreams.delete(a.runId);
    const timingAnchor=performance.now();
    if(this.incognito){
      this.incognitoChats.set(args.chat.id,clone(args.chat));
      this.incognitoRuns.set(args.run.runId,clone({...args.run,checkpoint:args.sequence}));
    }else{
      try{await this.repository.checkpoint(args);}catch(error){this.storageFailed(error as Error);throw error;}
    }
    if(Number.isFinite(args.run.timing?.elapsedMs))this.liveTimings.set(a.runId,{runId:a.runId,elapsedMs:args.run.timing.elapsedMs,anchor:timingAnchor,status:args.run.status});
    if(this.streams.get(a.chatId)?.runId===a.runId)this.streams.delete(a.chatId);
    a.sequence=args.sequence;
    if(!activeStatuses.includes(args.run.status)){this.completed.set(a.runId,a.sequence);if(this.completed.size>128)this.completed.delete(this.completed.keys().next().value!);}
    this.changed();return {sequence:args.sequence};
  }
  async request(method:string,args:any={},timeout?:number):Promise<any>{
    if(method==='state')return this.snapshot();
    if(method==='image.stage'||method==='image.preview'){
      if(!this.images)throw new Error('图片功能未配置');
      const exists=this.incognito?this.incognitoChats.has(args.chatId):await this.repository.call('chatPage',{id:args.chatId});
      if(!exists)throw new Error('对话不存在');
      if(method==='image.stage')return this.images.stage(args.chatId,args.data,args.name);
      if(args.fullSize!==undefined&&typeof args.fullSize!=='boolean')throw new Error('无效预览参数');
      return this.images.preview(args.chatId,args.id,args.fullSize??false);
    }
    if(method==='model.key.get'||method==='mcp.secrets.get'){
      if(typeof args.id!=='string'||!args.id||args.id.length>100)throw new Error('无效 ID');
      const kind=method==='model.key.get'?'model':'mcp',settings=this.repository.publicSettings();
      if(!(kind==='model'?settings.models:settings.mcp).some(item=>item.id===args.id))throw new Error(kind==='model'?'模型不存在':'MCP 配置不存在');
      const value=await this.repository.secret(kind,args.id);
      if(kind==='model')return value;
      try{
        const secrets=JSON.parse(value||'{}');
        if(!secrets||typeof secrets!=='object'||Array.isArray(secrets)||!Object.values(secrets).every(item=>typeof item==='string'))throw new Error();
        return secrets;
      }catch{throw new Error('MCP 凭据格式无效，请重新填写');}
    }
    if(method==='run.list')return this.incognito?{items:[...this.incognitoRuns.values()].reverse(),nextCursor:null}:this.repository.listRuns(args);
    if(method==='chat.list')return this.incognito?{items:[...this.incognitoChats.values()].sort((a,b)=>(b.updated??0)-(a.updated??0)),nextCursor:null}:this.repository.listChats({...args,...(this.profileId?{profileId:this.profileId}:{})});
    if(method==='chat.pin'){if(this.incognito)return true;await this.repository.call('pin',args);this.changed();return true;}
    if(method==='chat.get')return this.chatPage(args);
    if(method==='chat.select'){if(this.incognito){this.incognitoActiveChat=args.id;this.changed();return true;}await this.repository.call('select',args);this.changed();return true;}
    if(method==='run.get')return this.incognito?this.incognitoRuns.get(args.runId)??null:this.repository.run(args.runId);
    if(method==='chat.compact'){
      this.ready();this.idle();this.compacting=true;this.startPending++;
      try{
        const chat=await this.repository.chat(args.chatId);
        if(!chat)throw new Error('对话不存在');
        const model=this.repository.publicSettings().models.find(m=>m.id===(args.modelId??chat.modelId));
        if(!model)throw new Error('请先配置模型');
        const result=await this.backend.request('chat.compact',{chat,model},100000);
        await this.repository.call('compactChat',{id:chat.id,...result});
        this.changed();return result;
      }finally{this.compacting=false;this.startPending--;}
    }
    if(method==='skill.directory'){
      if(args.source==='builtin'){
        const pkg=packageById(args.id);
        if(!pkg)throw new Error('内置技能不存在');
        return installedSkillDirectory(this.repository.directory,pkg);
      }
      const skill=this.repository.publicSettings().skills.find(item=>item.id===args.id);
      if(!skill)throw new Error('技能不存在');
      return skill.directory;
    }
    if(method==='chat.send'||method==='run.start'){
      this.ready();
      if(this.compacting)throw new Error('请先停止任务');
      if(this.actives.size>=5)throw new Error('最多同时运行 5 个任务，请稍候或停止部分任务');
      const tabId=args.tabId??'';
      for(const active of this.actives.values()){
        if(tabId&&active.tabId===tabId)throw new Error('当前标签页已有任务正在执行');
        if(args.chatId&&active.chatId===args.chatId)throw new Error('当前对话已有任务正在执行');
      }
      this.startPending++;
      try{
        const runId=randomUUID();
        if(typeof args.text!=='string'||args.text.length>30000)throw new Error('消息不能超过 30000 字');
        const ids=args.attachmentIds??[];
        if(!Array.isArray(ids)||ids.length>MAX_CHAT_IMAGES||new Set(ids).size!==ids.length||!ids.every(id=>typeof id==='string'))throw new Error('每条消息最多 5 张不同图片');
        if(!args.text.trim()&&!ids.length)throw new Error('请输入消息或粘贴图片');
        if(ids.length&&!this.images)throw new Error('图片功能未配置');
        const attachments=await Promise.all(ids.map(id=>this.images!.meta(args.chatId,id)));
        if(args.kind&&args.kind!=='agent')throw new Error('未知任务执行类型');
        const mode=args.mode??'craft';
        if(!['ask','plan','craft'].includes(mode))throw new Error('无效任务执行模式');
        const settings=this.repository.publicSettings();
        const model=settings.models.find(m=>m.id===args.modelId);
        if(!model)throw new Error('模型不存在');
        let selectedSkill:{id:string;text:string}|undefined;
        if(args.skillId!==undefined){
          selectedSkill=await this.backend.request('skill.prepare',{id:args.skillId});
        }
        const created=now();
        const run={runId,kind:args.kind??'agent',mode,chatId:args.chatId,modelId:args.modelId,tabId,...(!this.incognito&&this.profileId?{profileId:this.profileId}:{}),status:'pending',created,updated:created,checkpoint:0,timing:{elapsedMs:0,sampledAt:created}};
        this.liveTimings.set(runId,{runId,elapsedMs:0,anchor:performance.now(),status:'pending'});
        let chat:any;
        if(this.incognito){
          const target=this.incognitoChats.get(args.chatId);
          if(!target)throw new Error('对话不存在');
          target.modelId=args.modelId;target.updated=now();
          if(args.sourceUrl&&!target.sourceUrl){target.sourceUrl=args.sourceUrl;target.sourceTitle=args.sourceTitle??'';target.sourceOrigin=args.sourceOrigin??'';}
          if(!target.messages.length)target.title=args.text.trim().slice(0,30)||'图片对话';
          target.messages.push({role:'user',runId,content:args.text,...(attachments?.length?{attachments}:{})});
          this.incognitoRuns.set(runId,clone(run));
          chat=clone(target);
        }else{
          chat=await this.repository.startRun({...args,attachments,run});
        }
        const previousTaskState=this.incognito?null:await this.repository.call('previousTaskState',{chatId:args.chatId});
        const {skills,mcp,toolLimits,executionLimits}=this.repository.runtimeConfig();
        run.timing.elapsedMs=Math.floor(Math.max(0,performance.now()-this.liveTimings.get(runId)!.anchor));
        const rawTabs=Array.isArray(args.tabContext)?args.tabContext:[];
        const tabContext=rawTabs.slice(0,20).map((t:any)=>({id:String(t.id??''),url:String(t.url??'').slice(0,300),title:String(t.title??'').slice(0,120),active:Boolean(t.active||t.id===tabId)}));
        const input=clone({run,chat,model,tabUrl:args.tabUrl,tabContext,selectedSkill,previousTaskState,config:{skills,mcp,toolLimits,executionLimits}});
        this.actives.set(runId,{runId,chatId:args.chatId,modelId:args.modelId,tabId,sequence:0});this.changed();
        try{return await this.backend.request('run.start',input,timeout);}catch(error){this.finishActive(runId);this.finishHostRun(runId);void this.backend.request('chat.stop',{runId}).catch(()=>{});await this.repository.call('recover',{runId}).catch(()=>{});throw error;}
      }finally{this.startPending--;}
    }
    if(method==='chat.stop'){if(this.actives.size>0)return this.backend.request(method,args,timeout);return true;}
    if(method==='run.permission'){if(!this.actives.has(args.runId))return true;return this.backend.request(method,args,timeout);}
    if(method==='run.plan.confirm'){if(!this.actives.has(args.runId))return true;return this.backend.request(method,args,timeout);}
    if(method==='run.interaction.respond'){if(!this.actives.has(args.runId))return true;return this.backend.request(method,args,timeout);}
    if(method==='run.handoff.start'){if(!this.actives.has(args.runId))throw new Error('当前没有运行中的任务');return this.backend.request(method,args,timeout);}
    if(['model.test','mcp.test','skill.read'].includes(method)){
      this.ready();
      if(method==='mcp.test'){this.idle();this.mcpChanged(args.id);this.startPending++;try{return await this.backend.request(method,args,timeout);}finally{this.startPending--;}}
      return this.backend.request(method,args,timeout);
    }
    if(method==='skill.import'){
      this.ready();this.idle();this.startPending++;
      try{
        const skill=await this.backend.request('skill.inspect',args);
        const existing=this.repository.publicSettings().skills.find(item=>
          sameSkillSource(item.directory,skill.directory)||item.sourceDirectory&&sameSkillSource(item.sourceDirectory,skill.directory)
        );
        const imported={...skill,id:existing?.id??skill.id,enabled:existing?.enabled??skill.enabled};
        const directory=await copyImportedSkill(this.repository.directory,imported);
        await this.repository.editConfig(({settings})=>{
          const record={...imported,sourceDirectory:skill.directory,directory};
          const index=settings.skills.findIndex(item=>item.id===imported.id);
          if(index<0)settings.skills.push(record);else settings.skills[index]=record;
        });
        this.changed();await this.sync();return imported.id;
      }finally{this.startPending--;}
    }
    if(method==='mcp.tools.classify'){
      this.idle();
      const server=this.repository.publicSettings().mcp.find(c=>c.id===args.id);
      if(!server||server.type==='builtin')throw new Error('仅可设置第三方工具分类');
      if(!['readonly','side_effect','unknown'].includes(args.classification))throw new Error('无效工具分类');
      const discovered=this.backend.state.mcp?.find((m:any)=>m.id===args.id)?.tools??[];
      const requested=args.all===true?args.tools:[{name:args.name,fingerprint:args.fingerprint}];
      if(!Array.isArray(requested)||!requested.length||requested.some((t:any)=>!t||typeof t.name!=='string'||typeof t.fingerprint!=='string'))throw new Error('请选择需要分类的工具');
      const selected=requested.map((t:any)=>discovered.find((current:any)=>current.name===t.name&&current.fingerprint===t.fingerprint));
      if(selected.some((t:any)=>!t))throw new Error('工具定义已变化，请刷新后重新设置');
      if(!selected.length)throw new Error('工具定义已变化，请刷新后重新设置');
      await this.repository.editConfig(data=>{
        const current=data.settings.mcp.find(c=>c.id===args.id);
        current.toolPolicies=Object.fromEntries([
          ...Object.entries(current.toolPolicies??{}),
          ...selected.map((tool:any)=>[tool.name,{classification:args.classification,fingerprint:tool.fingerprint}]),
        ]);
      });
      this.mcpChanged(args.id);await this.sync();this.changed();return true;
    }
    if(method==='tools.limit'){
      const name=typeof args.name==='string'?args.name.trim():'';
      const limit=Number(args.limit);
      if(!name||name.length>200)throw new Error('无效工具名称');
      if(!Number.isInteger(limit)||limit<1||limit>500)throw new Error('工具调用上限须为 1–500 之间的整数');
      await this.repository.editConfig(data=>{
        const next={...(data.settings.toolLimits??{})};
        if(limit===50&&!/^mcp:[a-f0-9]{64}$/.test(name))delete next[name];else next[name]=limit;
        data.settings.toolLimits=next;
      });
      this.changed();await this.sync();return limit;
    }
    if(method==='execution.limits'){
      const limits=normalizeExecutionLimits(args.value);
      await this.repository.editConfig(data=>{data.settings.executionLimits=limits;});
      this.changed();await this.sync();return limits;
    }
    const crud=new Set(['model.save','model.remove','chat.new','chat.remove','chat.removeMany','skill.toggle','skill.remove','mcp.save','mcp.toggle','mcp.remove','artifact.open','artifact.reveal','artifact.saveCopy']);
    if(!crud.has(method))return this.backend.request(method,args,timeout);
    if(method.startsWith('mcp.')||method.startsWith('skill.')||method==='model.remove')this.idle();
    if(method==='chat.remove'&&(this.startPending>0||[...this.actives.values()].some(a=>a.chatId===args.id)))throw new Error('请先停止任务');
    if(method==='chat.removeMany'&&(this.startPending>0||(this.actives.size>0&&(args.all===true||(Array.isArray(args.ids)&&[...this.actives.values()].some(a=>args.ids.includes(a.chatId)))))))throw new Error('请先停止任务');
    if(method==='chat.new'){
      const id=randomUUID();
      const entry={id,title:'新对话',modelId:this.repository.publicSettings().selectedModel,messages:[],traces:[],updated:now(),...(!this.incognito&&this.profileId?{profileId:this.profileId}:{}),...(args.sourceUrl?{sourceUrl:args.sourceUrl,sourceTitle:args.sourceTitle??'',sourceOrigin:args.sourceOrigin??''}:{})};
      if(this.incognito){this.incognitoChats.set(id,entry);this.incognitoActiveChat=id;}
      else await this.repository.call('newChat',entry);
      this.changed();return id;
    }
    if(method==='artifact.open'){
      if(!this.artifacts||!this.openArtifact)throw new Error('产物打开功能未配置');
      const file=await this.artifacts.resolveExisting(args.chatId,args.name);
      await this.openArtifact(file);
      return true;
    }
    if(method==='artifact.reveal'){
      if(!this.artifacts||!this.revealArtifact)throw new Error('产物定位功能未配置');
      const file=await this.artifacts.resolveExisting(args.chatId,args.name);
      this.revealArtifact(file);
      return true;
    }
    if(method==='artifact.saveCopy'){
      if(!this.artifacts||!this.saveArtifact)throw new Error('保存副本功能未配置');
      return this.saveArtifact(await this.artifacts.resolveExisting(args.chatId,args.name));
    }
    if(method==='chat.remove'){if(this.incognito){this.incognitoChats.delete(args.id);if(this.incognitoActiveChat===args.id)this.incognitoActiveChat=[...this.incognitoChats.keys()][0]??'';}else await this.repository.call('removeChat',args);await this.images?.removeChat(args.id);await this.toolResults?.removeChat(args.id);await this.artifacts?.removeChat(args.id);this.changed();return true;}
    if(method==='chat.removeMany'){let deleted:string[];if(this.incognito){deleted=args.all===true?[...this.incognitoChats.keys()]:(args.ids??[]);for(const id of deleted)this.incognitoChats.delete(id);if(deleted.includes(this.incognitoActiveChat))this.incognitoActiveChat=[...this.incognitoChats.keys()][0]??'';}else deleted=await this.repository.call('removeChats',args);for(const id of deleted){await this.images?.removeChat(id);await this.toolResults?.removeChat(id);await this.artifacts?.removeChat(id);}this.changed();return deleted.length;}
    let removedSkill:{id:string;directory?:string}|undefined;
    const result=await this.repository.editConfig(async data=>{
      const settings=data.settings;
      const putSecret=async(key:string,value:string)=>{if(value)data.secrets[key]=await this.repository.credentials.encrypt(value);else delete data.secrets[key];};
      if(method==='model.save'){
        const v=args.value??{},normalized=normalizeModels([{...v,id:v.id||randomUUID()}],true)[0];
        const {id,name,model:modelName,baseURL,contextWindow,reasoningEffort}=normalized,model={id,name,model:modelName,baseURL,contextWindow,...(reasoningEffort?{reasoningEffort}:{})};
        if(v.id&&v.id!==id&&settings.models.some(m=>m.id===id))throw new Error('模型 ID 标准化后重复');
        if('key' in v){if(typeof v.key!=='string')throw new Error('API Key 必须为字符串');await putSecret('model:'+model.id,v.key);}
        settings.models=settings.models.filter(m=>m.id!==model.id).concat(model);settings.selectedModel||=model.id;return model.id;
      }
      if(method==='model.remove'){settings.models=settings.models.filter(m=>m.id!==args.id);delete data.secrets['model:'+args.id];if(settings.selectedModel===args.id)settings.selectedModel=settings.models[0]?.id??'';return true;}
      if(method==='skill.toggle'||method==='skill.remove'){const skill=settings.skills.find(s=>s.id===args.id);if(!skill)throw new Error('技能不存在');if(method.endsWith('remove')){removedSkill={id:skill.id,directory:skill.directory};settings.skills=settings.skills.filter(s=>s.id!==args.id);}else skill.enabled=!!args.enabled;return true;}
      if(method==='mcp.save'){
        const v=args.value??{},config:any={id:v.id||randomUUID(),name:v.name,type:v.type,enabled:!!v.enabled};
        if(v.type==='builtin'){
          const pkg=packageById(v.id);
          if(pkg){
            const server=settings.mcp.find(c=>c.id===pkg.id);
            if(v.provider!==pkg.service.provider||server?.provider!==pkg.service.provider)throw new Error('无效内置服务');
            if('token' in v){
              const credential=pkg.service.credential;
              if(!credential)throw new Error('此服务无需凭据');
              const token=credential.normalize(v.token);
              await putSecret('mcp:'+pkg.id,token?JSON.stringify({[credential.key]:token}):'');
              if(!token)server.enabled=false;
              this.idle();
            }
            return pkg.id;
          }
          if(v.id!==FILESYSTEM_ID||v.provider!=='filesystem'||!settings.mcp.some(c=>c.id===FILESYSTEM_ID))throw new Error('无效内置服务');
          const directory=await filesystemDirectory(v.directory);this.idle();
          settings.mcp=settings.mcp.map(c=>c.id===FILESYSTEM_ID?{id:FILESYSTEM_ID,name:'本地文件',type:'builtin',provider:'filesystem',directory,enabled:config.enabled}:c);
          return FILESYSTEM_ID;
        }
        if(v.id===FILESYSTEM_ID||packageById(v.id)||v.provider)throw new Error('内置服务不能改为自定义服务');
        if(typeof config.id!=='string'||config.id.length>100||typeof config.name!=='string'||!config.name.trim())throw new Error('请填写有效的 MCP 服务名称');config.name=config.name.trim();
        if(v.type==='stdio'){if(typeof v.command!=='string'||!v.command.trim()||!Array.isArray(v.args??[])||!(v.args??[]).every((a:any)=>typeof a==='string'))throw new Error('请填写命令，参数须为字符串数组');Object.assign(config,{command:v.command.trim(),args:v.args??[]});}
        else if(v.type==='http'){if(typeof v.url!=='string')throw new Error('请输入 HTTP(S) MCP 地址');let url;try{url=new URL(v.url);}catch{throw new Error('请输入 HTTP(S) MCP 地址');}if(!['http:','https:'].includes(url.protocol)||url.username||url.password)throw new Error('请输入 HTTP(S) MCP 地址');config.url=v.url;}
        else throw new Error('无效 MCP 类型');
        if('secrets' in v){
          const secrets=v.secrets;
          if(!secrets||typeof secrets!=='object'||Array.isArray(secrets)||!Object.values(secrets).every(s=>typeof s==='string')){
            throw new Error('环境变量/请求头须为字符串对象');
          }
          await putSecret('mcp:'+config.id,Object.keys(secrets).length?JSON.stringify(secrets):'');
        }
        const previous=settings.mcp.find(c=>c.id===config.id);
        if(previous&&previous.type===config.type&&previous.command===config.command&&previous.url===config.url&&JSON.stringify(previous.args)===JSON.stringify(config.args))config.toolPolicies=previous.toolPolicies;
        settings.mcp=settings.mcp.filter(c=>c.id!==config.id).concat(config);return config.id;
      }
      const server=settings.mcp.find(c=>c.id===args.id);if(!server)throw new Error('MCP 配置不存在');
      if(method==='mcp.remove'){if(server.type==='builtin')throw new Error('内置服务请使用停用');settings.mcp=settings.mcp.filter(c=>c.id!==args.id);delete data.secrets['mcp:'+args.id];}
      else {
        if(server.type==='builtin'&&args.enabled){
          if(server.provider==='filesystem')await filesystemDirectory(server.directory);
          const credential=packageById(server.id)?.service.credential;
          if(credential&&!data.secrets['mcp:'+server.id])throw new Error('请先填写 '+credential.label);
          this.idle();
        }
        server.enabled=!!args.enabled;
      }return true;
    });
    if(method==='skill.remove'&&removedSkill)await removeImportedSkill(this.repository.directory,removedSkill);
    if(method.startsWith('mcp.'))this.mcpChanged(method==='mcp.save'?result:args.id);
    this.changed();if(!method.startsWith('chat.'))await this.sync(method.startsWith('mcp.')?[method==='mcp.save'?result:args.id]:[]);return result;
  }
}
