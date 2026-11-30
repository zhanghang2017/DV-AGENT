import {randomUUID} from 'node:crypto';
import path from 'node:path';
import {BackendBridge} from './backend.js';
import {Repository,clone,now,activeStatuses} from './repository.js';
import {normalizeModels} from './data-validation.js';
import {FILESYSTEM_ID,filesystemDirectory} from './filesystem.js';
import {builtinServiceDetails,builtinSkillRecords,installedSkillDirectory,packageById} from './builtin-packages.js';
import {copyImportedSkill,installBuiltinSkills,migrateImportedSkills,sameSkillSource} from './skills.js';

export class DesktopApplication {
  private active?:{runId:string;chatId:string;modelId:string;sequence:number};
  private startPending=false;
  private stream?:any;
  private pendingStream?:any;
  private streamTimer?:NodeJS.Timeout;
  private streamError='';
  private completed=new Map<string,number>();
  private interrupting?:Promise<void>;
  private checkpoints:Promise<unknown>=Promise.resolve();
  private ending='';
  private starting?:Promise<void>;
  private incompleteBuiltinSkills=new Set<string>();
  private skillMigrationIssues:Record<string,string>={};
  constructor(readonly repository:Repository,readonly backend:BackendBridge,private changed:()=>void,private reset:()=>void,
    private mcpChanged:(id:string)=>void=()=>{},private builtinSkillRoot=path.join(__dirname,'../defaults/skills')){}
  async snapshot(){
    const settings=this.repository.publicSettings();
    settings.mcp=settings.mcp.map(server=>({...server,package:server.type==='builtin'?builtinServiceDetails(server.id):undefined}));
    const loaded=this.backend.state.builtinSkills??[];
    const builtinSkills=builtinSkillRecords(this.repository.directory).map(({id,name,command,serviceId,requiresCredentials})=>{
      const skill=loaded.find((item:any)=>item.id===id)??{id,name,command,serviceId,requiresCredentials,error:'未加载'};
      return this.incompleteBuiltinSkills.has(id)?{...skill,error:'无法完整安装技能包'}:skill;
    });
    return {settings,builtinSkills,skillMigrationIssues:this.skillMigrationIssues,mcp:this.backend.state.mcp??[],
      running:this.active?await this.repository.run(this.active.runId):null,activeChat:await this.repository.call('selection')};
  }
  async chatPage(args:any){
    const value=await this.repository.call('chatPage',args),stream=this.stream;
    if(value&&stream?.chatId===value.id&&args.messageBefore===undefined){
      const item=value.messages.items.find((m:any)=>m._position===stream.messageIndex);
      if(item)item.content=stream.content;
      else value.messages.items.push({role:'assistant',content:stream.content,_id:`stream:${stream.runId}:${stream.messageIndex}`,_position:stream.messageIndex});
      value.streaming={runId:stream.runId,messageIndex:stream.messageIndex};
    }
    return value;
  }
  get status(){return this.backend.status;}
  get busy(){return !!this.active||this.startPending;}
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
  private storageFailed(error:Error){this.streamError=error.message;this.reset();this.active=undefined;this.changed();setTimeout(()=>{void this.stop().catch(()=>{});},0);}
  private idle(){if(this.active||this.startPending)throw new Error('请先停止任务');}
  private async sync(reconnect:string[]=[]){if(this.backend.status==='ready')try{await this.backend.request('config.update',{config:this.repository.runtimeConfig(),reconnect});}catch{await this.backend.stop();await this.interrupted();throw new Error('配置已保存，但 AI 后端同步失败，请重新连接');}}
  async event(event:any){
    if(event.event==='state'&&!event.state?.running&&this.active?.runId===this.ending){this.active=undefined;this.ending='';this.changed();}
    if(event.event!=='delta'||event.runId!==this.active?.runId||event.chatId!==this.active?.chatId||typeof event.content!=='string')return;
    this.pendingStream=this.stream=clone(event);
    if(!this.streamTimer)this.streamTimer=setTimeout(()=>{this.streamTimer=undefined;void this.flushStream().catch(error=>this.storageFailed(error));},500);
  }
  private async flushStream(){
    if(this.streamTimer){clearTimeout(this.streamTimer);this.streamTimer=undefined;}
    const stream=this.pendingStream;this.pendingStream=undefined;
    if(stream&&stream.runId===this.active?.runId)await this.repository.call('stream',stream);
  }
  interrupted():Promise<void>{
    if(this.interrupting)return this.interrupting;
    this.reset();const flushing=this.flushStream();this.stream=undefined;this.active=undefined;this.ending='';
    this.interrupting=(async()=>{await flushing;await this.repository.call('recover');this.changed();})().finally(()=>{this.interrupting=undefined;});
    return this.interrupting;
  }
  async host(method:string,args:any){
    if(method==='run.end'){if(this.active?.runId===args.runId)this.ending=args.runId;return true;}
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
    const a=this.active;
    if(!a||a.runId!==args.runId){if(this.completed.get(args.runId)===args.sequence)return {sequence:args.sequence};throw new Error('任务已失效');}
    if(args.sequence===a.sequence)return {sequence:a.sequence};
    if(!Number.isInteger(args.sequence)||args.sequence!==a.sequence+1||args.chat?.id!==a.chatId||args.run?.runId!==a.runId||args.run?.chatId!==a.chatId||args.run?.modelId!==a.modelId||!Array.isArray(args.chat.messages)||!Array.isArray(args.chat.traces)||!['running','waiting_permission','succeeded','failed','cancelled'].includes(args.run.status))throw new Error('任务检查点无效或乱序');
    if(this.streamTimer)clearTimeout(this.streamTimer);this.streamTimer=undefined;this.pendingStream=undefined;
    try{await this.repository.checkpoint(args);}catch(error){this.storageFailed(error as Error);throw error;}
    this.stream=undefined;
    a.sequence=args.sequence;
    if(!activeStatuses.includes(args.run.status)){this.completed.set(a.runId,a.sequence);if(this.completed.size>128)this.completed.delete(this.completed.keys().next().value!);}
    this.changed();return {sequence:args.sequence};
  }
  async request(method:string,args:any={},timeout?:number):Promise<any>{
    if(method==='state')return this.snapshot();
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
    if(method==='run.list')return this.repository.listRuns(args);
    if(method==='chat.list')return this.repository.listChats(args);
    if(method==='chat.pin'){await this.repository.call('pin',args);this.changed();return true;}
    if(method==='chat.get')return this.chatPage(args);
    if(method==='chat.select'){await this.repository.call('select',args);this.changed();return true;}
    if(method==='run.get')return this.repository.run(args.runId);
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
      this.ready();this.idle();this.startPending=true;
      try{
        const runId=randomUUID();
        if(typeof args.text!=='string'||!args.text.trim()||args.text.length>30000)throw new Error('请输入 1–30000 字的消息');
        if(args.kind&&args.kind!=='agent')throw new Error('未知任务执行类型');
        const settings=this.repository.publicSettings();
        const model=settings.models.find(m=>m.id===args.modelId);
        if(!model)throw new Error('模型不存在');
        let selectedSkill:{id:string;text:string}|undefined;
        if(args.skillId!==undefined){
          selectedSkill=await this.backend.request('skill.prepare',{id:args.skillId});
        }
        const run={runId,kind:args.kind??'agent',chatId:args.chatId,modelId:args.modelId,tabId:args.tabId??'',status:'pending',created:now(),updated:now(),checkpoint:0};
        const chat=await this.repository.startRun({...args,run});
        const {skills,mcp,toolLimits}=this.repository.runtimeConfig();
        const input=clone({run,chat,model,tabUrl:args.tabUrl,selectedSkill,config:{skills,mcp,toolLimits}});
        this.active={runId,chatId:args.chatId,modelId:args.modelId,sequence:0};this.changed();
        try{return await this.backend.request('run.start',input,timeout);}catch(error){void this.backend.request('chat.stop').catch(()=>{});await this.interrupted();throw error;}
      }finally{this.startPending=false;}
    }
    if(method==='chat.stop'){if(this.active)return this.backend.request(method,args,timeout);return true;}
    if(method==='run.permission'){if(args.runId!==this.active?.runId)return true;return this.backend.request(method,args,timeout);}
    if(['model.test','mcp.test','skill.read'].includes(method)){this.ready();if(method==='mcp.test')this.idle();return this.backend.request(method,args,timeout);}
    if(method==='skill.import'){
      this.ready();this.idle();this.startPending=true;
      try{
        const skill=await this.backend.request('skill.inspect',args);
        if(this.repository.publicSettings().skills.some(item=>
          sameSkillSource(item.directory,skill.directory)||item.sourceDirectory&&sameSkillSource(item.sourceDirectory,skill.directory)
        ))throw new Error('此技能已导入');
        const directory=await copyImportedSkill(this.repository.directory,skill);
        await this.repository.editConfig(({settings})=>{settings.skills.push({...skill,sourceDirectory:skill.directory,directory});});
        this.changed();await this.sync();return skill.id;
      }finally{this.startPending=false;}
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
    const crud=new Set(['model.save','model.remove','chat.new','chat.remove','skill.toggle','skill.remove','mcp.save','mcp.toggle','mcp.remove']);
    if(!crud.has(method))return this.backend.request(method,args,timeout);
    if(method.startsWith('mcp.')||method.startsWith('skill.')||method==='model.remove')this.idle();
    if(method==='chat.remove'&&(this.startPending||args.id===this.active?.chatId))throw new Error('请先停止任务');
    if(method==='chat.new'){const id=randomUUID();await this.repository.call('newChat',{id,title:'新对话',modelId:this.repository.publicSettings().selectedModel,messages:[],traces:[],updated:now()});this.changed();return id;}
    if(method==='chat.remove'){await this.repository.call('removeChat',args);this.changed();return true;}
    const result=await this.repository.editConfig(async data=>{
      const settings=data.settings;
      const putSecret=async(key:string,value:string)=>{if(value)data.secrets[key]=await this.repository.credentials.encrypt(value);else delete data.secrets[key];};
      if(method==='model.save'){
        const v=args.value??{},normalized=normalizeModels([{...v,id:v.id||randomUUID()}],true)[0];
        const {id,name,model:modelName,baseURL,contextWindow}=normalized,model={id,name,model:modelName,baseURL,contextWindow};
        if(v.id&&v.id!==id&&settings.models.some(m=>m.id===id))throw new Error('模型 ID 标准化后重复');
        if('key' in v){if(typeof v.key!=='string')throw new Error('API Key 必须为字符串');await putSecret('model:'+model.id,v.key);}
        settings.models=settings.models.filter(m=>m.id!==model.id).concat(model);settings.selectedModel||=model.id;return model.id;
      }
      if(method==='model.remove'){settings.models=settings.models.filter(m=>m.id!==args.id);delete data.secrets['model:'+args.id];if(settings.selectedModel===args.id)settings.selectedModel=settings.models[0]?.id??'';return true;}
      if(method==='skill.toggle'||method==='skill.remove'){const skill=settings.skills.find(s=>s.id===args.id);if(!skill)throw new Error('技能不存在');if(method.endsWith('remove'))settings.skills=settings.skills.filter(s=>s.id!==args.id);else skill.enabled=!!args.enabled;return true;}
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
    if(method.startsWith('mcp.'))this.mcpChanged(method==='mcp.save'?result:args.id);
    this.changed();if(!method.startsWith('chat.'))await this.sync(method.startsWith('mcp.')?[method==='mcp.save'?result:args.id]:[]);return result;
  }
}
