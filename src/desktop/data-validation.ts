import {randomUUID} from 'node:crypto';
import {packageById} from './builtin-packages.js';
import {isUuid} from './io-utils.js';

export const DEFAULT_CONTEXT_WINDOW=131072;
export function migrateImageToolLimit(limits:Record<string,number>|undefined){
  if(!limits||!Object.hasOwn(limits,'readimage'))return false;
  if(!Object.hasOwn(limits,'readImage'))limits.readImage=limits.readimage;
  delete limits.readimage;
  return true;
}
export const DEFAULT_EXECUTION_LIMITS={maxActiveMs:0,maxModelRequests:0};
export const DEFAULT_TOOL_ROUND_LIMIT=0;
export const DEFAULT_MAX_WAITING_MS=300000;
export const DEFAULT_TOOL_CLEAR_LIMITS={toolClearTriggerTokens:72000,toolClearKeepRecent:6,toolClearMinTokens:16000};
const EXECUTION_LIMIT_KEYS=new Set(['maxActiveMs','maxModelRequests','maxToolRounds','maxWaitingMs','toolClearTriggerTokens','toolClearKeepRecent','toolClearMinTokens']);
export function normalizeExecutionLimits(value:any=DEFAULT_EXECUTION_LIMITS){
  if(!value||typeof value!=='object'||Array.isArray(value)||Object.keys(value).some(k=>!EXECUTION_LIMIT_KEYS.has(k))||!Number.isSafeInteger(value.maxActiveMs)||value.maxActiveMs<0||value.maxActiveMs>604800000||!Number.isInteger(value.maxModelRequests)||value.maxModelRequests<0||value.maxModelRequests>10000)throw new Error('执行预算无效：时限须为 0–7 天，模型请求次数须为 0–10000（0 表示不限制）');
  const maxToolRounds=value.maxToolRounds??DEFAULT_TOOL_ROUND_LIMIT;
  const maxWaitingMs=value.maxWaitingMs??DEFAULT_MAX_WAITING_MS;
  if(!Number.isInteger(maxToolRounds)||maxToolRounds<0||maxToolRounds>10000)throw new Error('执行预算无效：工具轮数上限须为 0–10000 之间的整数（0 表示关闭）');
  if(!Number.isSafeInteger(maxWaitingMs)||maxWaitingMs<1||maxWaitingMs>604800000)throw new Error('执行预算无效：后台等待时限须为正整数（1–604800000 毫秒）');
  const trigger=value.toolClearTriggerTokens??DEFAULT_TOOL_CLEAR_LIMITS.toolClearTriggerTokens;
  const keep=value.toolClearKeepRecent??DEFAULT_TOOL_CLEAR_LIMITS.toolClearKeepRecent;
  const minTokens=value.toolClearMinTokens??DEFAULT_TOOL_CLEAR_LIMITS.toolClearMinTokens;
  if(!Number.isInteger(trigger)||(trigger!==0&&(trigger<4000||trigger>1000000)))throw new Error('执行预算无效：工具清理阈值须为 0（关闭）或 4000–1000000 之间的整数');
  if(!Number.isInteger(keep)||keep<0||keep>50)throw new Error('执行预算无效：保留最近工具结果数须为 0–50 之间的整数');
  if(!Number.isInteger(minTokens)||minTokens<1000||minTokens>500000)throw new Error('执行预算无效：单次最少清理须为 1000–500000 之间的整数');
  const normalized:Record<string,number>={maxActiveMs:value.maxActiveMs,maxModelRequests:value.maxModelRequests};
  if(maxToolRounds!==DEFAULT_TOOL_ROUND_LIMIT)normalized.maxToolRounds=maxToolRounds;
  if(maxWaitingMs!==DEFAULT_MAX_WAITING_MS)normalized.maxWaitingMs=maxWaitingMs;
  if(trigger!==DEFAULT_TOOL_CLEAR_LIMITS.toolClearTriggerTokens)normalized.toolClearTriggerTokens=trigger;
  if(keep!==DEFAULT_TOOL_CLEAR_LIMITS.toolClearKeepRecent)normalized.toolClearKeepRecent=keep;
  if(minTokens!==DEFAULT_TOOL_CLEAR_LIMITS.toolClearMinTokens)normalized.toolClearMinTokens=minTokens;
  return normalized as {maxActiveMs:number;maxModelRequests:number;maxToolRounds?:number;maxWaitingMs?:number;toolClearTriggerTokens?:number;toolClearKeepRecent?:number;toolClearMinTokens?:number};
}
export const FILE_NAMES=['models.json','browser-v2.json','runs.json'] as const;
export type FileName=typeof FILE_NAMES[number];
export type DataFiles=Record<FileName,any>;
export type ApprovalMode='approval'|'full_access';
export const emptyData=()=>({settings:{models:[] as any[],skills:[] as any[],mcp:[] as any[],selectedModel:'',approvalMode:'approval' as ApprovalMode,toolLimits:{} as Record<string,number>,executionLimits:{...DEFAULT_EXECUTION_LIMITS}},chats:[] as any[],runs:[] as any[],secrets:{} as Record<string,string>});
export type Data=ReturnType<typeof emptyData>;
const object=(v:any)=>!!v&&typeof v==='object'&&!Array.isArray(v);
const text=(v:any)=>typeof v==='string'&&!!v.trim();
const id=(v:any)=>text(v)&&v.length<=100;
const fail=():never=>{throw new Error('本地数据或检查点格式无效；原文件已保留');};
const unique=(values:any[],key:string)=>{const seen=new Set();for(const v of values){if(!object(v)||!id(v[key])||seen.has(v[key]))fail();seen.add(v[key]);}};
const cipher=(v:any)=>typeof v==='string'&&/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(v);

function endpoint(value:unknown){
  if(typeof value!=='string')throw new Error('请输入有效的模型地址');
  let url:URL;try{url=new URL(value);}catch{throw new Error('请输入有效的模型地址');}
  if(!['http:','https:'].includes(url.protocol)||!url.hostname||url.username||url.password||url.search||url.hash)throw new Error('请输入不含凭据、查询和片段的 HTTP(S) 模型地址');
  return value.trim().replace(/\/$/,'');
}
export function normalizeModels(entries:any,importing=false):any[]{
  if(!Array.isArray(entries))throw new Error('models.json 顶层必须为模型数组');
  let defaults=0;const ids=new Set();
  return entries.map(entry=>{
    if(!object(entry))fail();
    const model:any={id:entry.id??(importing?randomUUID():undefined),name:entry.name??(importing?entry.model:undefined),model:entry.model,baseURL:entry.baseURL};
    if(!Object.values(model).every(text))fail();
    for(const key of Object.keys(model))model[key]=model[key].trim();
    if(!id(model.id)||ids.has(model.id))throw new Error('模型 ID 无效或标准化后重复；原文件已保留');
    ids.add(model.id);endpoint(model.baseURL);
    if(entry.default!==undefined&&typeof entry.default!=='boolean'||(defaults+=Number(!!entry.default))>1)throw new Error('只能有一个默认模型');
    let contextWindow=entry.contextWindow??DEFAULT_CONTEXT_WINDOW;
    if(typeof contextWindow==='string'&&contextWindow.trim())contextWindow=Number(contextWindow.trim());
    if(!Number.isInteger(contextWindow)||contextWindow<4096||contextWindow>10000000)throw new Error('上下文窗口须为 4096–10000000 之间的整数');
    let reasoningEffort=entry.reasoningEffort;
    if(typeof reasoningEffort==='string')reasoningEffort=reasoningEffort.trim().toLowerCase();
    if(reasoningEffort===undefined||reasoningEffort===null||reasoningEffort==='')reasoningEffort=undefined;
    else if(typeof reasoningEffort!=='string'||!['none','minimal','low','medium','high'].includes(reasoningEffort))throw new Error('推理强度须为 none、minimal、low、medium 或 high');
    if(entry.encryptedKey!==undefined&&!cipher(entry.encryptedKey))fail();
    if('key' in entry&&(!importing||typeof entry.key!=='string'))fail();
    return {...model,contextWindow,...(reasoningEffort?{reasoningEffort}:{}),...(entry.encryptedKey?{encryptedKey:entry.encryptedKey}:{}),...('key' in entry?{key:entry.key}:{}),default:!!entry.default};
  });
}

export function decodeFiles(files:DataFiles,importing=false):Data{
  const entries=normalizeModels(files['models.json'],importing);
  const source=files['browser-v2.json'],runs=files['runs.json'];
  if(!object(source)||!object(source.settings??{})||!object(runs)||runs.version!==1||!Array.isArray(runs.runs))fail();
  const settings=source.settings??{};
  if('tabs' in source||'models' in settings||'selectedModel' in settings)throw new Error('旧版数据格式不再自动迁移；原文件已保留');
  const data=emptyData();
  data.settings.executionLimits=normalizeExecutionLimits(settings.executionLimits);
  data.settings.skills=settings.skills??[];data.settings.mcp=settings.mcp??[];data.settings.approvalMode=settings.approvalMode??'approval';data.chats=source.conversations??[];data.runs=runs.runs;data.secrets=source.secrets??{};
  if(![data.settings.skills,data.settings.mcp,data.chats,data.runs].every(Array.isArray)||!object(data.secrets)||!Object.entries(data.secrets).every(([k,v])=>k.startsWith('mcp:')&&cipher(v)))fail();
  // Model credentials belong in the returned state, never in the input file map.
  data.secrets={...data.secrets};
  for(const entry of entries){
    const {encryptedKey,key,default:isDefault,...model}=entry;
    data.settings.models.push(model);
    if(encryptedKey)data.secrets['model:'+model.id]=encryptedKey;
    if(isDefault)data.settings.selectedModel=model.id;
  }
  data.settings.selectedModel||=data.settings.models[0]?.id??'';
  validateData(data);return data;
}

// Runtime validation is independent of the one-time JSON import format.
export function validateData(data:Data){
  if(!data||!object(data.settings)||![data.settings.models,data.settings.skills,data.settings.mcp,data.chats,data.runs].every(Array.isArray)||!object(data.secrets))fail();
  normalizeModels(data.settings.models);
  data.settings.executionLimits=normalizeExecutionLimits(data.settings.executionLimits);
  if(typeof data.settings.selectedModel!=='string'||data.settings.selectedModel&&!data.settings.models.some(m=>m.id===data.settings.selectedModel))fail();
  if(data.settings.approvalMode===undefined)data.settings.approvalMode='approval';
  else if(data.settings.approvalMode!=='approval'&&data.settings.approvalMode!=='full_access')throw new Error('操作权限模式无效');
  if(data.settings.toolLimits!==undefined){
    if(!object(data.settings.toolLimits))throw new Error('工具调用上限配置格式无效');
    for(const [name,limit] of Object.entries(data.settings.toolLimits)){
      if(!text(name)||name.length>200||!Number.isInteger(limit)||limit<1||limit>500)throw new Error('工具调用上限须为 1–500 之间的整数');
    }
    migrateImageToolLimit(data.settings.toolLimits);
  }
  if(!Object.entries(data.secrets).every(([k,v])=>/^(model|mcp):/.test(k)&&cipher(v)))fail();
  unique(data.settings.skills,'id');unique(data.settings.mcp,'id');unique(data.chats,'id');unique(data.runs,'runId');
  for(const skill of data.settings.skills)if(!text(skill.name)||typeof skill.description!=='string'||!text(skill.directory)||typeof skill.enabled!=='boolean'||(skill.sourceDirectory!==undefined&&!text(skill.sourceDirectory)))fail();
  for(const server of data.settings.mcp){
    if(!text(server.name)||typeof server.enabled!=='boolean')fail();
    if('builtinToolClassifications' in server||'builtinToolEffectTypes' in server||'builtinToolLocatorFields' in server||'builtinTrusted' in server)fail();
    if(server.toolPolicies!==undefined){
      if(!object(server.toolPolicies))fail();
      for(const [name,policy] of Object.entries(server.toolPolicies) as [string,any][]){
        if(!text(name)||!object(policy)||!['readonly','side_effect','unknown'].includes(policy.classification)||!/^[a-f0-9]{64}$/.test(policy.fingerprint))fail();
      }
    }
    if(server.type==='builtin'){
      const pkg=packageById(server.id);
      if(pkg&&server.provider===pkg.service.provider){
        if(pkg.service.credential&&server.enabled&&!data.secrets['mcp:'+server.id])fail();
      }else if(server.id!=='builtin-filesystem'||server.provider!=='filesystem'||!text(server.directory))fail();
    }
    else if(server.id==='builtin-filesystem'||server.provider)fail();
    else if(server.type==='stdio'){if(!text(server.command)||!Array.isArray(server.args)||!server.args.every((a:any)=>typeof a==='string'))fail();}
    else if(server.type==='http'){
      if(!text(server.url))fail();let url:URL;try{url=new URL(server.url);}catch{fail();}
      if(!['http:','https:'].includes(url!.protocol)||url!.username||url!.password)fail();
    }else fail();
  }
  for(const chat of data.chats){
    if(!Array.isArray(chat.messages)||!Array.isArray(chat.traces))fail();
    for(const message of chat.messages){
      if(!object(message)||!['system','user','assistant','tool'].includes(message.role)||!(message.content===null||typeof message.content==='string'))fail();
      if(message.role==='tool'&&!text(message.tool_call_id))fail();
      if(message.reasoning!==undefined&&(message.role!=='assistant'||typeof message.reasoning!=='string'))fail();
      if(message.runId!==undefined&&(typeof message.runId!=='string'||!message.runId))fail();
      if(message.reasoningElapsedMs!==undefined&&(message.role!=='assistant'||!Number.isFinite(message.reasoningElapsedMs)||message.reasoningElapsedMs<0))fail();
      if(message.reasoningStatus!==undefined&&(message.role!=='assistant'||!['thinking','completed','failed','cancelled','interrupted'].includes(message.reasoningStatus)))fail();
      if(message.attachments!==undefined){
        if(message.role!=='user'||!Array.isArray(message.attachments)||message.attachments.length>5)fail();
        const ids=new Set();
        for(const image of message.attachments){
          if(!object(image)||!isUuid(image.id)||ids.has(image.id)||typeof image.name!=='string'||image.name.length>200||!['image/png','image/jpeg','image/webp','image/gif'].includes(image.mimeType)||!['bytes','width','height','modelWidth','modelHeight'].every(key=>Number.isSafeInteger(image[key])&&image[key]>0)||image.bytes>20*1024*1024||Math.max(image.modelWidth,image.modelHeight)>2048||Object.keys(image).some(key=>!['id','name','mimeType','bytes','width','height','modelWidth','modelHeight'].includes(key)))fail();
          ids.add(image.id);
        }
      }
      if(message.tool_calls!==undefined){
        if(!Array.isArray(message.tool_calls))fail();
        for(const call of message.tool_calls)if(!object(call)||!text(call.id)||call.type!=='function'||!object(call.function)||!text(call.function.name)||typeof call.function.arguments!=='string')fail();
      }
    }
    for(const trace of chat.traces)if(!object(trace)||!text(trace.id)||!text(trace.status))fail();
  }
  for(const run of data.runs)if(!['pending','running','waiting_permission','waiting_user','succeeded','failed','cancelled','interrupted'].includes(run.status))fail();
}
