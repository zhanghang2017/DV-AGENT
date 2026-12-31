import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdir,mkdtemp,rm,readFile,writeFile,readdir} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {DatabaseSync} from 'node:sqlite';
import {Repository} from '../dist/desktop/repository.js';
import {DesktopApplication} from '../dist/desktop/application.js';
import {decodeFiles} from '../dist/desktop/data-validation.js';
import {installBuiltinSkill,migrateImportedSkills} from '../dist/desktop/skills.js';
import {installedSkillDirectory,packageById,packageRuntime,initializePackageServices} from '../dist/desktop/builtin-packages.js';

const credentials={encrypt:async value=>Buffer.from('test:'+value).toString('base64'),decrypt:async value=>Buffer.from(value,'base64').toString().slice(5)};
const model={id:'m',name:'Model',model:'fixture',baseURL:'https://example.test/v1'};
const chat={id:'c',title:'History',modelId:'m',messages:[{role:'user',content:'hello'}],traces:[],updated:1};
async function fixture(t,seed={}){const directory=await mkdtemp(path.join(tmpdir(),'dv-sqlite-')),repositories=[];t.after(async()=>{for(const r of repositories)await r.close().catch(()=>{});await rm(directory,{recursive:true,force:true,maxRetries:10});});for(const [name,value] of Object.entries(seed))await writeFile(path.join(directory,name),typeof value==='string'?value:JSON.stringify(value));const open=async(auth=credentials)=>{const repository=new Repository(directory,auth);repositories.push(repository);await repository.load();return repository;};return {directory,open};}
const seed=()=>({'models.json':[{...model,default:true}],'browser-v2.json':{settings:{},conversations:[structuredClone(chat)]}});

test('clearing AI credentials preserves other providers and Modal preferences across storage reopen',async t=>{
  const f=await fixture(t),r=await f.open();
  await r.call('searchProviderSet',{provider:'bocha',apiKeyEnc:'fixture-bocha',enabled:true});
  await r.call('searchProviderSet',{provider:'tavily',apiKeyEnc:'fixture-tavily',enabled:true});
  await r.call('searchProviderSet',{provider:'bocha',clearKey:true});
  assert.deepEqual(await r.call('searchProviderRuntimeConfig'),{
    provider:'tavily',enabled:true,baseUrl:'',apiKeyEnc:'fixture-tavily',
  });
  await r.call('modalSet',{enabled:false,tokenIdEnc:'fixture-id'});
  await r.call('modalSet',{tokenSecretEnc:'fixture-secret'});
  await r.close();

  const reopened=await f.open();
  const {prefs,...previewConfig}=await reopened.call('aiCredentialPreviewConfig');
  assert.equal(prefs.modalEnabled,false);
  assert.deepEqual(previewConfig,{
    searchKeys:{tavily:'fixture-tavily',bocha:'',serper:''},
    modalTokenId:'fixture-id',modalTokenSecret:'fixture-secret',
  });
  await reopened.call('searchProviderSet',{provider:'tavily',clearKey:true});
  assert.equal((await reopened.call('browserPrefs')).searchProviderEnabled,false);
  await reopened.call('modalSet',{clearCredentials:true});
  assert.deepEqual(await reopened.call('modalRuntimeConfig'),{
    enabled:false,tokenIdEnc:'',tokenSecretEnc:'',
  });
});

test('third party tool classifications persist, reject stale definitions and survive metadata edits',async t=>{
  const f=await fixture(t,seed()),r=await f.open();
  const fingerprint='a'.repeat(64),backend={status:'ready',state:{mcp:[{id:'s',tools:[{name:'custom_write',fingerprint}]}]},request:async()=>true};
  const revoked=[];
  const app=new DesktopApplication(r,backend,()=>{},()=>{},id=>revoked.push(id));
  await app.request('mcp.save',{value:{id:'s',name:'Service',type:'http',url:'https://example.test/mcp',enabled:true}});
  await app.request('mcp.tools.classify',{id:'s',name:'custom_write',fingerprint,classification:'side_effect'});
  assert.deepEqual(r.publicSettings().mcp[0].toolPolicies.custom_write,{classification:'side_effect',fingerprint});
  await assert.rejects(app.request('mcp.tools.classify',{id:'s',name:'custom_write',fingerprint:'b'.repeat(64),classification:'readonly'}),/定义已变化/);
  await app.request('mcp.save',{value:{id:'s',name:'Renamed',type:'http',url:'https://example.test/mcp',enabled:true}});
  assert.equal(r.publicSettings().mcp[0].toolPolicies.custom_write.classification,'side_effect');
  const reopened=await f.open();
  assert.equal(reopened.publicSettings().mcp[0].toolPolicies.custom_write.fingerprint,fingerprint);
  await app.request('mcp.save',{value:{id:'s',name:'Renamed',type:'http',url:'https://other.test/mcp',enabled:true}});
  assert.equal(r.publicSettings().mcp[0].toolPolicies,undefined);
  assert.ok(revoked.includes('s'));
});

test('message pagination keeps whole task groups and their linked tools and timing',async t=>{
  const files=seed(),value=files['browser-v2.json'].conversations[0];
  value.messages=Array.from({length:230},(_,i)=>({role:'assistant',content:`step ${i}`,runId:i<20?'a':i<180?'b':'c'}));
  value.messages[35].tool_calls=[{id:'early-tool',type:'function',function:{name:'read',arguments:'{}'}}];
  value.messages[35].reasoning='Check evidence';value.messages[35].reasoningElapsedMs=1234;
  value.traces=[{id:'early-tool',name:'read',status:'调用结束',detail:'ok'},...Array.from({length:150},(_,i)=>({id:`other-${i}`,name:'read',status:'调用结束',detail:'ok'}))];
  const f=await fixture(t,files),r=await f.open();
  const db=new DatabaseSync(path.join(f.directory,'dv-agent.sqlite'));
  for(const [runId,answerMessageIndex] of [['a',19],['b',179],['c',229]]){
    const run={runId,chatId:'c',modelId:'m',created:1,status:'succeeded',checkpoint:1,timing:{elapsedMs:42000,sampledAt:1},answerMessageIndex};
    db.prepare('INSERT INTO runs VALUES (?,?,?,?)').run(runId,'c',1,JSON.stringify(run));
  }
  db.close();
  const page=await r.call('chatPage',{id:'c'});
  assert.equal(page.messages.items.length,210);
  assert.equal(page.messages.items[0]._position,20);
  assert.equal(page.messages.nextCursor,20);
  assert.deepEqual(page.linkedTraces.map(trace=>trace.id),['early-tool']);
  assert.equal(page.messages.items.find(message=>message.reasoning).reasoningElapsedMs,1234);
  assert.deepEqual(page.turnRuns.map(run=>run.runId),['b','c']);
  assert.equal(page.turnRuns[0].timing.elapsedMs,42000);
  assert.equal(page.turnRuns[0].answerMessageIndex,179);
  const older=await r.call('chatPage',{id:'c',messageBefore:20});
  assert.equal(older.messages.items.length,20);assert.equal(older.messages.nextCursor,null);
  assert.deepEqual(older.turnRuns.map(run=>run.runId),['a']);
});

test('message pages include referenced tool records independently of trace pagination',async t=>{
  const files=seed(),value=files['browser-v2.json'].conversations[0];
  value.messages=Array.from({length:240},(_,i)=>({role:'user',content:'message '+i}));
  for(const [position,id] of [[230,'tool-0'],[100,'tool-202']]){
    value.messages[position]={role:'assistant',content:null,reasoning:'需要查询',reasoningStatus:'completed',tool_calls:[{id,type:'function',function:{name:'read',arguments:'{}'}}]};
    value.messages[position+1]={role:'tool',tool_call_id:id,content:'result'};
  }
  value.traces=Array.from({length:205},(_,i)=>({id:'tool-'+i,name:'read',status:'调用结束',detail:'result '+i}));
  const {open}=await fixture(t,files),r=await open();
  const latest=await r.call('chatPage',{id:'c'});
  assert.equal(latest.messages.items.length,100);
  assert.equal(latest.traces.items.some(trace=>trace.id==='tool-0'),false);
  assert.deepEqual(latest.linkedTraces.map(trace=>trace.id),['tool-0']);
  assert.equal(latest.traces.items.find(trace=>trace.id==='tool-202').messagePosition,100);
  assert.equal(latest.traces.items.find(trace=>trace.id==='tool-204').messagePosition,null);
  const older=await r.call('chatPage',{id:'c',messageBefore:latest.messages.nextCursor});
  assert.deepEqual(older.linkedTraces.map(trace=>trace.id),['tool-202']);
  assert.equal(older.messages.items.find(message=>message.reasoning)?.reasoning,'需要查询');
});

test('reasoning-only live overlays persist through interruption and remain separate from content',async t=>{
  const {open}=await fixture(t,seed()),r=await open();
  const service=new DesktopApplication(r,{status:'ready',state:{},request:async(_,args)=>({runId:args.run.runId}),stop:async()=>{}},()=>{},()=>{});
  const {runId}=await service.request('chat.send',{chatId:'c',modelId:'m',text:'think'});
  await service.event({event:'delta',runId,chatId:'c',messageIndex:2,content:'',reasoning:'第一段思考',reasoningStatus:'thinking',phase:'thinking'});
  let page=await service.request('chat.get',{id:'c'});
  assert.equal(page.messages.items.at(-1).content,'');
  assert.equal(page.messages.items.at(-1).reasoning,'第一段思考');
  assert.equal(page.streaming.phase,'thinking');
  await service.event({event:'delta',runId,chatId:'c',messageIndex:2,content:'',reasoning:'第一段思考，第二段',reasoningStatus:'thinking',phase:'thinking'});
  await service.interrupted();
  await r.close();
  const reopened=await open();page=await reopened.call('chatPage',{id:'c'});
  assert.equal(page.messages.items.at(-1).reasoning,'第一段思考，第二段');
  assert.equal(page.messages.items.at(-1).content,'');
  assert.equal(page.messages.items.at(-1).reasoningStatus,'interrupted');
});

test('chatPage preserves turnRuns artifacts and chatId across reload',async t=>{
  const {open}=await fixture(t,seed()),r=await open();
  const chat=await r.call('chat',{id:'c'});
  const artifacts=[{id:'a1',name:'report.pdf',path:'/tmp/report.pdf',previewUrl:'artifact://chat/abc/report.pdf',mimeType:'application/pdf',sizeBytes:42,updatedAt:100}];
  const run={runId:'r-art-page',chatId:'c',status:'done',checkpoint:0,created:1,updated:2,artifacts};
  await r.call('start',{chatId:'c',modelId:'m',text:'make pdf',run});
  await r.call('checkpoint',{runId:'r-art-page',sequence:1,chat:{...chat,messages:[...chat.messages,{role:'user',runId:'r-art-page',content:'make pdf'},{role:'assistant',runId:'r-art-page',content:'done'}]},run:{...run,artifacts}});
  await r.close();
  const reopened=await open();
  const page=await reopened.call('chatPage',{id:'c'});
  const turnRun=page.turnRuns.find(tr=>tr.runId==='r-art-page');
  assert.ok(turnRun);
  assert.equal(turnRun.chatId,'c');
  assert.deepEqual(turnRun.artifacts,artifacts);
});

test('readImage limit migration persists, prefers the new key and preserves old tool history',async t=>{
  const files=seed();
  const messages=files['browser-v2.json'].conversations[0].messages;
  messages.push({role:'assistant',content:null,tool_calls:[{id:'old-image-call',type:'function',function:{name:'readimage',arguments:'{}'}}]},
    {role:'tool',tool_call_id:'old-image-call',content:JSON.stringify({meta:{id:'old-image',name:'local.png'}})});
  const f=await fixture(t,files);let r=await f.open();await r.close();
  for(const [limits,expected] of [[{readimage:12,browser_read:9},{readImage:12,browser_read:9}],[{readimage:12,readImage:7},{readImage:7}]]){
    const db=new DatabaseSync(path.join(f.directory,'dv-agent.sqlite'));
    db.prepare('INSERT OR REPLACE INTO metadata(key,body) VALUES (?,?)').run('toolLimits',JSON.stringify(limits));db.close();
    r=await f.open();
    assert.deepEqual(r.publicSettings().toolLimits,expected);
    assert.deepEqual(r.runtimeConfig().toolLimits,expected);
    assert.deepEqual((await r.call('config')).settings.toolLimits,expected);
    assert.deepEqual((await r.chat('c')).messages,messages);
    await r.close();
    r=await f.open();assert.deepEqual(r.publicSettings().toolLimits,expected);await r.close();
  }
});
test('generic execution limits, notes and timing survive restart and are exposed without rewriting history',async t=>{
  const f=await fixture(t,seed()),r=await f.open();
  const service=new DesktopApplication(r,{status:'offline',state:{}},()=>{},()=>{});
  assert.deepEqual(r.publicSettings().executionLimits,{maxActiveMs:0,maxModelRequests:0});
  for(const value of [{maxActiveMs:-1,maxModelRequests:100},{maxActiveMs:0,maxModelRequests:-1},{maxActiveMs:0,maxModelRequests:2,businessRule:true}])await assert.rejects(service.request('execution.limits',{value}),/执行预算/);
  await service.request('execution.limits',{value:{maxActiveMs:0,maxModelRequests:7}});
  assert.equal(r.runtimeConfig().executionLimits.maxModelRequests,7);
  const state={goal:'opaque goal',currentStep:'step',completed:['model claim'],pending:[],blockers:[],references:[]};
  await r.startRun({chatId:'c',modelId:'m',text:'go',run:{runId:'r',chatId:'c',modelId:'m',created:1,status:'pending',checkpoint:0}});
  const current=await r.chat('c');
  const descendantMetrics={modelRequests:16,modelMs:800,toolCalls:3,promptTokens:100,completionTokens:20};
  await r.checkpoint({runId:'r',sequence:1,chat:current,run:{runId:'r',chatId:'c',modelId:'m',created:1,status:'cancelled',checkpoint:1,stopReason:'budget_exhausted',taskState:state,metrics:{modelRequests:1,modelMs:300,toolCalls:0,toolMs:0,authorizationMs:20},descendantMetrics,modelRequests:[{id:'model_1',invocationStatus:'succeeded',durationMs:300}]}});
  const detail=await service.request('chat.get',{id:'c'});
  assert.equal(detail.execution.stopReason,'budget_exhausted');assert.deepEqual(detail.execution.taskState,state);
  assert.equal(detail.execution.metrics.modelRequests,1);
  assert.deepEqual(detail.execution.descendantMetrics,descendantMetrics);
  assert.deepEqual((await r.call('previousTaskState',{chatId:'c'})).state,state);
  assert.deepEqual((await r.chat('c')).messages,current.messages);
  await r.close();const reopened=await f.open();
  assert.deepEqual(reopened.publicSettings().executionLimits,{maxActiveMs:0,maxModelRequests:7});
  assert.deepEqual((await reopened.run('r')).taskState,state);
  assert.equal((await reopened.run('r')).modelRequests[0].durationMs,300);
  const reloadedService=new DesktopApplication(reopened,{status:'offline',state:{}},()=>{},()=>{});
  assert.deepEqual((await reloadedService.request('chat.get',{id:'c'})).execution.descendantMetrics,descendantMetrics);
});
test('manual compaction locks tasks, persists metadata only and preserves history across restart',async t=>{
  const f=await fixture(t,seed()),r=await f.open();
  let release,called;
  const captured=new Promise(resolve=>{called=resolve;});
  const wait=new Promise(resolve=>{release=resolve;});
  const backend={status:'ready',state:{},request:async(method,args)=>{
    assert.equal(method,'chat.compact');assert.deepEqual(args.chat.messages,chat.messages);
    called();await wait;
    return {compact:{upto:1,summary:'fixture summary'},context:{tokens:20,limit:4096,compacted:true}};
  }};
  const service=new DesktopApplication(r,backend,()=>{},()=>{});
  const pending=service.request('chat.compact',{chatId:'c',modelId:'m'});
  await captured;
  await assert.rejects(service.request('chat.compact',{chatId:'c',modelId:'m'}),/请先停止任务/);
  await assert.rejects(service.request('chat.send',{chatId:'c',modelId:'m',text:'blocked'}),/请先停止任务/);
  await assert.rejects(service.request('chat.remove',{id:'c'}),/请先停止任务/);
  release();await pending;
  assert.equal(service.busy,false);
  const value=await r.chat('c');assert.deepEqual(value.messages,chat.messages);
  assert.equal(value.compact.summary,'fixture summary');
  backend.request=async()=>{throw new Error('summary failed');};
  await assert.rejects(service.request('chat.compact',{chatId:'c',modelId:'m'}),/summary failed/);
  assert.equal(service.busy,false);assert.deepEqual(await r.chat('c'),value);
  await r.close();const reopened=await f.open();assert.deepEqual(await reopened.chat('c'),value);
});
function sql(directory,fn){const db=new DatabaseSync(path.join(directory,'dv-agent.sqlite'));try{return fn(db);}finally{db.close();}}
const noCrypto={encrypt:async()=>{throw new Error('encryption unavailable');},decrypt:async()=>{throw new Error('decryption unavailable');}};
const figmaServer={id:'builtin-figma',name:'Figma',type:'builtin',provider:'figma',enabled:true};
const otherServer={id:'other',name:'Fixture',type:'stdio',command:'node',args:[],enabled:false};
const storedSecret=(directory,key)=>sql(directory,db=>{const row=db.prepare('SELECT body FROM credentials WHERE key=?').get(key);return row?JSON.parse(row.body):undefined;});
const storageVersion=directory=>sql(directory,db=>{const row=db.prepare("SELECT body FROM metadata WHERE key='credentialStorageVersion'").get();return row?JSON.parse(row.body):undefined;});
async function legacyDatabase(t,version=0){
  const f=await fixture(t,seed()),r=await f.open();await r.close();
  const values={'model:m':'legacy-key','mcp:builtin-figma':JSON.stringify({FIGMA_ACCESS_TOKEN:'legacy-token'}),'mcp:other':await credentials.encrypt(JSON.stringify({TOKEN:'other-token'}))};
  if(version===0)for(const key of ['model:m','mcp:builtin-figma'])values[key]=await credentials.encrypt(values[key]);
  sql(f.directory,db=>{
    if(version===0)db.prepare("DELETE FROM metadata WHERE key='credentialStorageVersion'").run();
    else db.prepare("UPDATE metadata SET body=? WHERE key='credentialStorageVersion'").run(JSON.stringify(version));
    for(const [index,server] of [figmaServer,otherServer].entries())db.prepare('INSERT INTO mcp_servers VALUES (?,?,?)').run(server.id,index,JSON.stringify(server));
    for(const [key,value] of Object.entries(values))db.prepare('INSERT INTO credentials VALUES (?,?)').run(key,JSON.stringify(value));
  });
  return {...f,values};
}

test('offline credential editors reveal all model and MCP values while snapshots stay private and storage stays encrypted',async t=>{
  const {directory,open}=await fixture(t),r=await open();
  await initializePackageServices(r);
  const service=new DesktopApplication(r,{status:'failed',message:'offline',state:{}},()=>{},()=>{});
  await service.request('model.save',{value:{...model,key:'fixture-key'}});
  await service.request('mcp.save',{value:{...figmaServer,token:' fixture-token '}});
  for(const value of [otherServer,{id:'http',name:'HTTP',type:'http',url:'https://example.test/mcp',enabled:false}]){
    const secrets=value.type==='stdio'?{TOKEN:'stdio-token',EXTRA:'extra-value'}:{Authorization:'Bearer http-token'};
    await service.request('mcp.save',{value:{...value,secrets}});
    assert.deepEqual(await service.request('mcp.secrets.get',{id:value.id}),secrets);
    assert.equal(storedSecret(directory,'mcp:'+value.id),await credentials.encrypt(JSON.stringify(secrets)));
    await service.request('mcp.save',{value});
    assert.deepEqual(await service.request('mcp.secrets.get',{id:value.id}),secrets);
  }
  assert.equal(await service.request('model.key.get',{id:'m'}),'fixture-key');
  assert.deepEqual(await service.request('mcp.secrets.get',{id:'builtin-figma'}),{FIGMA_ACCESS_TOKEN:'fixture-token'});
  assert.equal(storedSecret(directory,'model:m'),await credentials.encrypt('fixture-key'));
  assert.equal(storedSecret(directory,'mcp:builtin-figma'),await credentials.encrypt(JSON.stringify({FIGMA_ACCESS_TOKEN:'fixture-token'})));
  assert.equal(storageVersion(directory),2);
  assert.doesNotMatch(JSON.stringify(await service.snapshot()),/fixture-key|fixture-token|stdio-token|http-token|extra-value/);
  await service.request('model.save',{value:{...model,name:'Renamed'}});
  await r.close();const reopened=await open();
  assert.equal(await reopened.secret('model','m'),'fixture-key');
  const next=new DesktopApplication(reopened,{status:'failed',message:'offline',state:{}},()=>{},()=>{});
  await next.request('mcp.toggle',{id:'builtin-figma',enabled:true});
  await next.request('mcp.save',{value:{...figmaServer,token:''}});
  assert.equal(reopened.publicSettings().mcp.find(s=>s.id==='builtin-figma').enabled,false);
  assert.deepEqual(await next.request('mcp.secrets.get',{id:'builtin-figma'}),{});
  await next.request('model.save',{value:{...model,key:''}});
  assert.equal(await next.request('model.key.get',{id:'m'}),'');
  assert.equal(storedSecret(directory,'model:m'),undefined);
  for(const method of ['model.key.get','mcp.secrets.get']){
    for(const id of ['missing',null,{},''])await assert.rejects(next.request(method,{id}));
  }
});

test('legacy encrypted SQLite credentials retain exact ciphertext without requiring crypto during upgrade',async t=>{
  const {directory,open,values}=await legacyDatabase(t),r=await open(noCrypto);
  for(const [key,value] of Object.entries(values))assert.equal(storedSecret(directory,key),value);
  assert.equal(storageVersion(directory),2);assert.deepEqual(await r.chat('c'),chat);
  await r.close();const reopened=await open();
  assert.equal(await reopened.secret('model','m'),'legacy-key');
  assert.deepEqual(JSON.parse(await reopened.secret('mcp','builtin-figma')),{FIGMA_ACCESS_TOKEN:'legacy-token'});
});

test('version 1 plaintext credentials are re-encrypted once and other MCP ciphertext is preserved',async t=>{
  const {directory,open,values}=await legacyDatabase(t,1),r=await open();
  assert.equal(storedSecret(directory,'model:m'),await credentials.encrypt('legacy-key'));
  assert.equal(storedSecret(directory,'mcp:builtin-figma'),await credentials.encrypt(values['mcp:builtin-figma']));
  assert.equal(storedSecret(directory,'mcp:other'),values['mcp:other']);
  assert.equal(storageVersion(directory),2);assert.equal(await r.secret('model','m'),'legacy-key');
  await r.close();const reopened=await open({...credentials,encrypt:noCrypto.encrypt});
  assert.deepEqual(JSON.parse(await reopened.secret('mcp','builtin-figma')),{FIGMA_ACCESS_TOKEN:'legacy-token'});
});

test('plaintext migration preserves all original values on encryption or transaction failure and can retry',async t=>{
  const {directory,open,values}=await legacyDatabase(t,1);
  let encrypted=0;
  await assert.rejects(open({...credentials,encrypt:async value=>{if(++encrypted===2)throw new Error('encryption failed');return credentials.encrypt(value);}}),/encryption failed/);
  const unchanged=()=>{for(const [key,value] of Object.entries(values))assert.equal(storedSecret(directory,key),value);assert.equal(storageVersion(directory),1);};
  unchanged();
  sql(directory,db=>db.exec("CREATE TRIGGER fail_credentials BEFORE INSERT ON metadata WHEN NEW.key='credentialStorageVersion' BEGIN SELECT RAISE(ABORT,'migration write failed'); END"));
  await assert.rejects(open(),/migration write failed/);unchanged();
  sql(directory,db=>db.exec('DROP TRIGGER fail_credentials'));
  const r=await open();assert.equal(storageVersion(directory),2);assert.equal(await r.secret('model','m'),'legacy-key');
});

test('JSON import encrypts plaintext model overrides and preserves all MCP ciphertext',async t=>{
  const input=seed();input['models.json'][0]={...model,key:'imported-key',encryptedKey:await credentials.encrypt('old-key')};
  input['browser-v2.json'].settings.mcp=[figmaServer,otherServer];
  const secrets={'mcp:builtin-figma':await credentials.encrypt(JSON.stringify({FIGMA_ACCESS_TOKEN:'imported-token'})),'mcp:other':await credentials.encrypt(JSON.stringify({TOKEN:'other-token'}))};
  input['browser-v2.json'].secrets=secrets;
  const {directory,open}=await fixture(t,input);
  await assert.rejects(open(noCrypto),/encryption unavailable/);
  assert.deepEqual(JSON.parse(await readFile(path.join(directory,'browser-v2.json'),'utf8')).secrets,secrets);
  const r=await open({...credentials,decrypt:noCrypto.decrypt});
  assert.equal(storedSecret(directory,'model:m'),await credentials.encrypt('imported-key'));
  for(const [key,value] of Object.entries(secrets))assert.equal(storedSecret(directory,key),value);
  assert.equal((await readdir(directory)).filter(n=>n.endsWith('.json')).length,0);
});

test('MCP credential reads reject malformed decrypted data and crypto errors without returning the payload',async t=>{
  const {open}=await fixture(t),r=await open();
  await r.editConfig(data=>{data.settings.mcp.push(otherServer);});
  const service=new DesktopApplication(r,{status:'failed',message:'offline',state:{}},()=>{},()=>{});
  for(const raw of ['secret-invalid-json','null','[]','{"TOKEN":123}']){
    await r.editConfig(async data=>{data.secrets['mcp:other']=await credentials.encrypt(raw);});
    await assert.rejects(service.request('mcp.secrets.get',{id:'other'}),error=>!error.message.includes(raw));
  }
  const fail=new DesktopApplication({publicSettings:()=>({models:[model]}),secret:noCrypto.decrypt},{status:'failed',message:'offline',state:{}},()=>{},()=>{});
  await assert.rejects(fail.request('model.key.get',{id:'m'}),/decryption unavailable/);
});

test('built-in skill updates its shipped copy and preserves local edits',async t=>{
  const {directory}=await fixture(t);
  const bundled=path.join(directory,'bundled'),scripts=path.join(bundled,'scripts');
  const installed=path.join(directory,'installed'),seedFile=path.join(bundled,'SKILL.md'),active=path.join(installed,'SKILL.md');
  await mkdir(scripts,{recursive:true});
  await writeFile(path.join(scripts,'server.mjs'),'// release 1');
  await writeFile(seedFile,'release 1');
  await installBuiltinSkill(installed,bundled);
  assert.equal(await readFile(active,'utf8'),'release 1');
  await writeFile(seedFile,'release 2');
  await installBuiltinSkill(installed,bundled);
  assert.equal(await readFile(active,'utf8'),'release 2');
  await writeFile(active,'local edit');
  await writeFile(path.join(scripts,'server.mjs'),'// release 3');
  await writeFile(seedFile,'release 3');
  await installBuiltinSkill(installed,bundled);
  assert.equal(await readFile(active,'utf8'),'local edit');
  assert.equal(await readFile(path.join(installed,'scripts','server.mjs'),'utf8'),'// release 3');
});

test('the built Figma package installs together and starts its application copy',async t=>{
  const {directory}=await fixture(t);
  const pkg=packageById('builtin-figma'),root=path.resolve('dist/defaults/skills');
  const installed=installedSkillDirectory(directory,pkg);
  await installBuiltinSkill(installed,path.join(root,pkg.folder));
  for(const file of ['SKILL.md','registration.js','scripts/export.js','scripts/selection.cjs',pkg.service.entry,'scripts/THIRD-PARTY-NOTICES.txt']){
    assert.deepEqual(await readFile(path.join(installed,file)),await readFile(path.join(root,pkg.folder,file)));
  }
  const {mcp:[server]}=packageRuntime({mcp:[{id:pkg.id,type:'builtin',provider:pkg.service.provider}]},process.execPath,root);
  assert.deepEqual(server.args,[path.join(root,pkg.folder,pkg.service.entry)]);
  assert.notEqual(server.args[0],path.join(installed,pkg.service.entry));
});

test('external skill migration preserves identity and source files and retries inaccessible skills',async t=>{
  const {directory,open}=await fixture(t);
  const repository=await open();
  const source=path.join(directory,'old-guide'),missing=path.join(directory,'missing-guide');
  await mkdir(source);await writeFile(path.join(source,'SKILL.md'),'legacy markdown');
  await repository.editConfig(({settings})=>{
    settings.skills=[
      {id:'legacy',name:'Legacy',description:'Guide',directory:source,enabled:false},
      {id:'retry',name:'Retry',description:'Guide',directory:missing,enabled:true},
    ];
  });
  assert.match((await migrateImportedSkills(repository)).retry,/仍使用原目录/);
  const [legacy,retry]=repository.publicSettings().skills;
  assert.equal(legacy.enabled,false);assert.equal(legacy.sourceDirectory,source);
  assert.equal(path.dirname(legacy.directory),path.join(directory,'skills','external'));
  assert.equal(await readFile(path.join(legacy.directory,'SKILL.md'),'utf8'),'legacy markdown');
  assert.equal(await readFile(path.join(source,'SKILL.md'),'utf8'),'legacy markdown');
  assert.equal(retry.directory,missing);
  const service=new DesktopApplication(repository,{status:'stopped',state:{}},()=>{},()=>{});
  assert.equal(await service.request('skill.directory',{id:'builtin-figma',source:'builtin'}),installedSkillDirectory(directory,packageById('builtin-figma')));
  assert.equal(await service.request('skill.directory',{id:legacy.id,source:'external'}),legacy.directory);
  await mkdir(missing);await writeFile(path.join(missing,'SKILL.md'),'available again');
  assert.deepEqual(Object.keys(await migrateImportedSkills(repository)),[]);
  assert.equal(repository.publicSettings().skills[0].directory,legacy.directory);
  assert.equal(repository.publicSettings().skills[1].sourceDirectory,missing);
});

test('v1 upgrade preserves history; pins survive checkpoints and restart and cascade on delete',async t=>{
  const {directory,open}=await fixture(t,seed());let r=await open();await r.close();
  sql(directory,db=>db.exec('DROP TABLE conversation_pins; PRAGMA user_version=1'));
  r=await open();assert.equal(sql(directory,db=>db.prepare('PRAGMA user_version').get().user_version),5);
  assert.deepEqual(await r.chat('c'),chat);assert.equal((await r.listChats()).items[0].pinned,false);
  const service=new DesktopApplication(r,{status:'failed',message:'offline',state:{}},()=>{},()=>{});
  await service.request('chat.pin',{id:'c',pinned:true});assert.equal((await r.chat('c')).updated,1);
  const run={runId:'pin-run',chatId:'c',modelId:'m',status:'pending',checkpoint:0};
  const value=await r.startRun({chatId:'c',modelId:'m',text:'hello',run});
  await r.checkpoint({runId:'pin-run',sequence:1,run:{...run,status:'succeeded'},chat:value});
  assert.equal((await r.listChats()).items[0].pinned,true);
  await r.close();r=await open();assert.equal((await r.listChats()).items[0].pinned,true);
  await assert.rejects(r.call('pin',{id:'c',pinned:'true'}),/参数/);
  await assert.rejects(r.call('pin',{id:'missing',pinned:true}),/不存在/);
  await r.call('pin',{id:'c',pinned:false});assert.equal((await r.listChats()).items[0].pinned,false);
  await r.call('pin',{id:'c',pinned:true});await r.call('removeChats',{ids:['c']});
  assert.equal(sql(directory,db=>db.prepare('SELECT count(*) AS n FROM conversation_pins').get().n),0);
});

test('title search spans all pages with literal matching and stable pinned ordering',async t=>{
  const input=seed();input['browser-v2.json'].conversations=Array.from({length:125},(_,i)=>({...structuredClone(chat),id:'s'+String(i).padStart(3,'0'),title:`模型 Search ${i}`,updated:1,messages:[]}));
  input['browser-v2.json'].conversations.push({...structuredClone(chat),id:'special',title:'100% _ " <安全>',updated:2});
  const {open}=await fixture(t,input),r=await open();
  await r.call('pin',{id:'s000',pinned:true});await r.call('pin',{id:'s001',pinned:true});
  let cursor,items=[];do{const page=await r.listChats({query:'seARCH',cursor});items.push(...page.items);cursor=page.nextCursor;}while(cursor);
  assert.equal(items.length,125);assert.equal(new Set(items.map(c=>c.id)).size,125);
  assert.deepEqual(items.slice(0,3).map(c=>c.id),['s001','s000','s124']);
  assert.equal((await r.listChats({query:'模型 Search 0'})).items[0].id,'s000');
  assert.deepEqual((await r.listChats({query:'% _ " <'})).items.map(c=>c.id),['special']);
  assert.equal((await r.listChats({query:'missing'})).items.length,0);
  await assert.rejects(r.listChats({query:{}}),/搜索/);
  await assert.rejects(r.listChats({cursor:[1,'bad']}),/游标/);
});

test('migration preserves exact content, encrypted keys, tabs and orphan runs; removes source files',async t=>{
  const encryptedKey=await credentials.encrypt('fixture-key'),input=seed();input['models.json'][0].encryptedKey=encryptedKey;input['tabs.json']={urls:['https://example.test/'],active:0};input['runs.json']={version:1,runs:[{runId:'orphan',chatId:'removed',status:'succeeded'}]};
  const {directory,open}=await fixture(t,input),repository=await open();
  assert.deepEqual(await repository.chat('c'),chat);assert.equal(await repository.secret('model','m'),'fixture-key');assert.deepEqual(await repository.call('tabs'),input['tabs.json']);assert.equal((await repository.run('orphan')).chatId,'removed');
  assert.deepEqual((await readdir(directory)).filter(n=>n.endsWith('.json')),[]);
  assert.equal(sql(directory,db=>JSON.parse(db.prepare('SELECT body FROM credentials WHERE key=?').get('model:m').body)),encryptedKey);
  await repository.close();const reopened=await open();assert.deepEqual(await reopened.chat('c'),chat);assert.equal(reopened.publicSettings().selectedModel,'m');
});

test('migration validator does not mutate source maps',()=>{const files={...seed(),'runs.json':{version:1,runs:[]}};const before=JSON.stringify(files);decodeFiles(files);assert.equal(JSON.stringify(files),before);});

test('invalid sources and encryption failure remain intact and can retry initialization',async t=>{
  const {directory,open}=await fixture(t,{'models.json':[model,{...model,id:' m '}]});const original=await readFile(path.join(directory,'models.json'),'utf8');await assert.rejects(open(),/重复/);assert.equal(await readFile(path.join(directory,'models.json'),'utf8'),original);
  await writeFile(path.join(directory,'models.json'),JSON.stringify([{...model,key:'fixture-key'}]));await assert.rejects(open({...credentials,encrypt:async()=>{throw new Error('unavailable');}}),/unavailable/);assert.match(await readFile(path.join(directory,'models.json'),'utf8'),/fixture-key/);
  const r=await open();assert.equal(await r.secret('model','m'),'fixture-key');
});

test('journal is validated in memory and can repair corrupt included sources',async t=>{
  const files={...seed(),'runs.json':{version:1,runs:[]}},input={'models.json':'{broken','checkpoint.json':{version:1,files}};
  const {directory,open}=await fixture(t,input);const r=await open();assert.equal((await r.chat('c')).id,'c');assert.equal((await readdir(directory)).some(n=>n.endsWith('.json')),false);
});

test('malformed or unknown-path journals never overwrite or delete sources',async t=>{
  const input=seed();input['checkpoint.json']={version:2,files:{'../outside.json':{}}};const {directory,open}=await fixture(t,input);await assert.rejects(open(),/无效/);assert.deepEqual(JSON.parse(await readFile(path.join(directory,'browser-v2.json'),'utf8')),input['browser-v2.json']);
});

test('committed migration resumes cleanup without reimporting and rejects modified source hashes',async t=>{
  const {directory,open}=await fixture(t,seed()),r=new Repository(directory,credentials);t.after(()=>r.close().catch(()=>{}));
  r.cleanup=async()=>{throw new Error('cleanup interrupted');};await assert.rejects(r.load(),/cleanup interrupted/);
  const raw=await readFile(path.join(directory,'browser-v2.json'),'utf8');await writeFile(path.join(directory,'browser-v2.json'),raw+' ');await assert.rejects(open(),/改变/);
  await writeFile(path.join(directory,'browser-v2.json'),raw);const resumed=await open();assert.equal((await resumed.listChats()).items.length,1);assert.deepEqual(await resumed.call('cleanup'),[]);
});

test('unknown database versions and corruption are rejected without replacement',async t=>{
  const {directory,open}=await fixture(t);let r=await open();await r.close();sql(directory,db=>db.exec('PRAGMA user_version=999'));await assert.rejects(open(),/版本/);assert.equal(sql(directory,db=>db.prepare('PRAGMA user_version').get().user_version),999);
  await writeFile(path.join(directory,'dv-agent.sqlite'),'invalid database');await assert.rejects(open());assert.equal(await readFile(path.join(directory,'dv-agent.sqlite'),'utf8'),'invalid database');
});

test('offline CRUD hides credentials; state carries no historical messages or runs',async t=>{
  const {open}=await fixture(t),r=await open(),service=new DesktopApplication(r,{status:'failed',message:'offline',state:{}},()=>{},()=>{});
  const id=await service.request('model.save',{value:{...model,key:'fixture-key'}}),chatId=await service.request('chat.new');const state=await service.snapshot();assert.equal(state.settings.models[0].hasKey,true);assert.equal(state.activeChat,chatId);assert.equal(state.chats,undefined);assert.equal(state.runs,undefined);assert.doesNotMatch(JSON.stringify(state),/fixture-key|encryptedKey/);
  await assert.rejects(service.request('chat.send',{chatId,modelId:id,text:'go'}),/offline/);await service.request('model.remove',{id});assert.ok(await r.chat(chatId));
});

test('pagination has stable cursors, message IDs and no cross-chat writes',async t=>{
  const input=seed();input['browser-v2.json'].conversations=Array.from({length:125},(_,i)=>({...structuredClone(chat),id:'c'+String(i).padStart(3,'0'),updated:i,messages:i===0?Array.from({length:240},(_,j)=>({role:'user',content:'m'+j})):[]}));
  const {directory,open}=await fixture(t,input),r=await open();let cursor,ids=[];do{const page=await r.listChats({cursor});ids.push(...page.items.map(c=>c.id));cursor=page.nextCursor;}while(cursor);assert.equal(ids.length,125);assert.equal(new Set(ids).size,125);
  const first=await r.call('chatPage',{id:'c000'}),second=await r.call('chatPage',{id:'c000',messageBefore:first.messages.nextCursor});assert.equal(first.messages.items.length,100);assert.equal(first.messages.items[0].content,'m140');assert.equal(second.messages.items.at(-1).content,'m139');
  const before=sql(directory,db=>db.prepare('SELECT id,body FROM messages WHERE chat_id=?').all('c000'));
  await r.call('newChat',{...chat,id:'other'});await r.call('stream',{chatId:'other',messageIndex:1,content:'partial'});await r.call('stream',{chatId:'other',messageIndex:1,content:'done'});
  assert.deepEqual(sql(directory,db=>db.prepare('SELECT id,body FROM messages WHERE chat_id=?').all('c000')),before);
  const a=await r.call('chatPage',{id:'other'});await r.call('stream',{chatId:'other',messageIndex:1,content:'updated'});const b=await r.call('chatPage',{id:'other'});assert.equal(a.messages.items.at(-1)._id,b.messages.items.at(-1)._id);
});

test('checkpoint is atomic, idempotent and rejects stale sequence; deletes cascade',async t=>{
  const {directory,open}=await fixture(t,seed()),r=await open();const run={runId:'r',chatId:'c',modelId:'m',status:'pending',checkpoint:0};const value=await r.startRun({chatId:'c',modelId:'m',text:'go',run}),args={runId:'r',sequence:1,run:{...run,status:'running'},chat:{...value,title:'changed'}};
  sql(directory,db=>db.exec("CREATE TRIGGER fail_run BEFORE UPDATE ON runs BEGIN SELECT RAISE(ABORT,'disk failure'); END"));await assert.rejects(r.checkpoint(args),/disk failure/);assert.equal((await r.chat('c')).title,'History');assert.equal((await r.run('r')).checkpoint,0);
  sql(directory,db=>db.exec('DROP TRIGGER fail_run'));await r.checkpoint(args);await r.checkpoint({...args,chat:{...args.chat,title:'duplicate'}});assert.equal((await r.chat('c')).title,'changed');await assert.rejects(r.checkpoint({...args,sequence:3}),/乱序/);
  await r.call('removeChats',{ids:['c']});assert.equal(await r.chat('c'),null);assert.equal(await r.run('r'),null);assert.equal(sql(directory,db=>db.prepare('SELECT count(*) AS n FROM messages').get().n),0);
});

test('restart repairs interrupted tools without replaying operations and preserves partial stream',async t=>{
  const input=seed();input['browser-v2.json'].conversations[0].messages=[{role:'assistant',content:null,tool_calls:[{id:'tool',type:'function',function:{name:'browser_click',arguments:'{}'}}]}];input['browser-v2.json'].conversations[0].traces=[{id:'tool',status:'执行中'}];input['runs.json']={version:1,runs:[{runId:'r',chatId:'c',status:'running'}]};
  const {open}=await fixture(t,input),r=await open();assert.equal((await r.run('r')).status,'interrupted');assert.equal((await r.chat('c')).messages.at(-1).tool_call_id,'tool');assert.equal((await r.chat('c')).traces[0].status,'已中断');
  await r.call('stream',{chatId:'c',messageIndex:2,content:'partial'});await r.worker.terminate();const reopened=await open();assert.equal((await reopened.chat('c')).messages.at(-1).content,'partial');
});

test('worker exit rejects pending and subsequent operations',async t=>{const {open}=await fixture(t),r=await open();await r.worker.terminate();await assert.rejects(r.listChats(),/关闭|退出/);});

test('response timing persists with history pages and freezes interrupted partial streams on recovery',async t=>{
  const {open}=await fixture(t,seed()),r=await open();
  const run={runId:'timed',chatId:'c',modelId:'m',status:'running',checkpoint:0,messageStartIndex:2,timing:{elapsedMs:12345,sampledAt:1}};
  await r.startRun({chatId:'c',modelId:'m',text:'go',run});
  await r.call('stream',{chatId:'c',messageIndex:2,content:'partial'});
  await r.close();
  const next=await open(),page=await next.call('chatPage',{id:'c'});
  assert.deepEqual(page.messages.items.at(-1).responseTiming,{runId:'timed',elapsedMs:12345,status:'interrupted'});
  assert.equal((await next.run('timed')).timing.elapsedMs,12345);
  await next.close();
  const again=await open();
  assert.deepEqual((await again.chat('c')).messages.at(-1).responseTiming,page.messages.items.at(-1).responseTiming);
  assert.equal((await again.chat('c')).messages[0].responseTiming,undefined);
});

test('desktop timing interpolates without wall-clock drift and freezes at permission/terminal snapshots',async t=>{
  const {open}=await fixture(t,seed()),r=await open();
  const run={runId:'clock',chatId:'c',modelId:'m',status:'running',checkpoint:0};
  const value=await r.startRun({chatId:'c',modelId:'m',text:'go',run});
  const app=new DesktopApplication(r,{state:{}},()=>{},()=>{});
  app.active={runId:'clock',chatId:'c',modelId:'m',sequence:0};
  let clock=1000;
  t.mock.method(performance,'now',()=>clock);
  const checkpoint=(sequence,status,elapsedMs)=>app.host('run.checkpoint',{runId:'clock',sequence,run:{...run,status,timing:{elapsedMs,sampledAt:Date.now()}},chat:value});
  await checkpoint(1,'running',1000);
  clock+=2500;
  t.mock.method(Date,'now',()=>1e12);
  assert.equal((await app.snapshot()).running.timing.elapsedMs,3500);
  await checkpoint(2,'waiting_permission',3500);clock+=90000;
  assert.equal((await app.snapshot()).running.timing.elapsedMs,3500);
  await checkpoint(3,'succeeded',4000);clock+=90000;
  assert.equal((await app.snapshot()).running.timing.elapsedMs,4000);
});

test('application validates checkpoint identity and sequence; live overlays do not overwrite older assistant messages',async t=>{
  const {open}=await fixture(t,seed()),r=await open();let input,changes=0;
  const service=new DesktopApplication(r,{status:'ready',state:{},request:async(method,args)=>{input=args;return {runId:args.run.runId};},stop:async()=>{}},()=>{changes++;},()=>{});
  const {runId}=await service.request('chat.send',{chatId:'c',modelId:'m',text:'next'});
  const args={runId,sequence:1,run:{...input.run,status:'running'},chat:input.chat};
  await service.host('run.checkpoint',args);await service.host('run.checkpoint',{...args,chat:{...input.chat,title:'duplicate'}});assert.equal((await r.chat('c')).title,'History');
  await assert.rejects(service.host('run.checkpoint',{...args,sequence:3}),/乱序/);await assert.rejects(service.host('run.checkpoint',{...args,sequence:2,run:{...args.run,modelId:'other'}}),/无效/);
  const beforeDelta=changes;
  await service.event({event:'delta',runId,chatId:'c',messageIndex:2,content:'stream text'});
  const page=await service.request('chat.get',{id:'c'});
  assert.equal(changes,beforeDelta);
  assert.deepEqual(page.streaming,{runId,messageIndex:2});
  assert.equal(page.messages.items.at(-1).content,'stream text');
  assert.equal((await r.chat('c')).messages.length,2);
  await service.interrupted();assert.equal((await r.chat('c')).messages.at(-1).content,'stream text');await assert.rejects(service.host('run.checkpoint',{...args,sequence:2}),/失效/);
});

test('run pagination and concurrent configuration/start operations preserve the selected model',async t=>{
  const input=seed();input['models.json'].push({...model,id:'other',default:false});input['runs.json']={version:1,runs:Array.from({length:110},(_,i)=>({runId:'r'+i,status:'succeeded',chatId:'c',created:i}))};
  const {open}=await fixture(t,input),r=await open(),first=await r.listRuns(),second=await r.listRuns({cursor:first.nextCursor}),third=await r.listRuns({cursor:second.nextCursor});assert.equal(first.items.length,50);assert.equal(third.items.length,10);assert.equal(new Set([...first.items,...second.items,...third.items].map(v=>v.runId)).size,110);
  const start=r.startRun({chatId:'c',modelId:'other',text:'go',run:{runId:'new',chatId:'c',modelId:'other',status:'pending',checkpoint:0}}),edit=r.editConfig(async data=>{data.settings.skills=[];});await Promise.all([start,edit]);assert.equal(r.publicSettings().selectedModel,'other');await r.close();const next=await open();assert.equal(next.publicSettings().selectedModel,'other');
});

test('selection and tabs restore after restart; model deletion keeps history',async t=>{const {open}=await fixture(t,seed()),r=await open();await r.call('select',{id:'c'});await r.call('saveTabs',{urls:['https://example.test/',''],active:1});await r.close();const next=await open();assert.equal(await next.call('selection'),'c');assert.equal((await next.call('tabs')).active,1);});

test('Python has no application storage or encryption dependency',async()=>{for(const name of ['app.py','runtime.py','context.py','mcp_client.py'])assert.doesNotMatch(await readFile(path.join('packages/ai/dv_agent',name),'utf8'),/dataDir|atomic_write|write_text|write_bytes|from \.store|encryptedKey|secret\.encrypt|secret\.decrypt/);});

test('model contextWindow defaults to 128K and validates bounds',async t=>{
  const {open}=await fixture(t,seed()),r=await open();
  assert.equal(r.publicSettings().models[0].contextWindow,131072);
  const service=new DesktopApplication(r,{status:'failed',message:'offline',state:{}},()=>{},()=>{});
  const id=await service.request('model.save',{value:{...model,id:'custom',contextWindow:65536}});
  assert.equal(r.publicSettings().models.find(m=>m.id===id).contextWindow,65536);
  await assert.rejects(service.request('model.save',{value:{...model,id:'bad',contextWindow:100}}),/上下文窗口/);
});

test('model reasoningEffort validates, persists, and clears to omitted',async t=>{
  const {open}=await fixture(t,seed()),r=await open();
  const service=new DesktopApplication(r,{status:'failed',message:'offline',state:{}},()=>{},()=>{});
  const id=await service.request('model.save',{value:{...model,id:'effort',reasoningEffort:'medium'}});
  assert.equal(r.publicSettings().models.find(m=>m.id===id).reasoningEffort,'medium');
  await service.request('model.save',{value:{...model,id:'effort',reasoningEffort:''}});
  assert.equal('reasoningEffort' in r.publicSettings().models.find(m=>m.id===id),false);
  await assert.rejects(service.request('model.save',{value:{...model,id:'bad-effort',reasoningEffort:'ultra'}}),/推理强度/);
});

test('fresh repository seeds from defaultModelsPath without deleting seed file',async t=>{
  const {directory}=await fixture(t);
  const distDefaultPath=path.resolve('dist/defaults/models.json');
  assert.deepEqual(JSON.parse(await readFile(distDefaultPath,'utf8')),[]);
  const seedPath=path.join(directory,'seed-models.json');
  await writeFile(seedPath,JSON.stringify([{...model,default:true}]));
  const r=new Repository(directory,credentials,v=>v,seedPath);
  try{
    await r.load();
    const models=r.publicSettings().models;
    assert.equal(models.length,1);
    assert.ok(models.every(m=>m.hasKey===false));
    assert.equal(JSON.parse(await readFile(seedPath,'utf8')).length,models.length);
  }finally{await r.close().catch(()=>{});}
});

test('envFallback provides model keys when SQLite has none and defers to saved credentials',async t=>{
  const {directory}=await fixture(t,seed());
  const prevDefault=process.env.DV_AGENT_API_KEY,prevModel=process.env.DV_AGENT_MODEL_KEY_M;
  process.env.DV_AGENT_API_KEY='env-default-key';
  const r=new Repository(directory,credentials,v=>v,undefined,true);
  try{
    await r.load();
    assert.equal(r.publicSettings().models[0].hasKey,true);
    assert.equal(await r.secret('model','m'),'env-default-key');
    const service=new DesktopApplication(r,{status:'failed',message:'offline',state:{}},()=>{},()=>{});
    await assert.rejects(service.host('credential.model',{id:'m',allowSharedModelKey:false}),/独立凭据/);
    process.env.DV_AGENT_MODEL_KEY_M='env-specific-key';
    assert.equal(await r.secret('model','m'),'env-specific-key');
    assert.equal(await service.host('credential.model',{id:'m',allowSharedModelKey:false}),'env-specific-key');
    await service.request('model.save',{value:{...model,key:'saved-key'}});
    assert.equal(await r.secret('model','m'),'saved-key');
    assert.equal(await service.host('credential.model',{id:'m',allowSharedModelKey:false}),'saved-key');
  }finally{
    if(prevDefault===undefined)delete process.env.DV_AGENT_API_KEY;else process.env.DV_AGENT_API_KEY=prevDefault;
    if(prevModel===undefined)delete process.env.DV_AGENT_MODEL_KEY_M;else process.env.DV_AGENT_MODEL_KEY_M=prevModel;
    await r.close().catch(()=>{});
  }
});

test('toolLimits defaults to empty (50 per tool), persists via tools.limit, and validates bounds',async t=>{
  const {open}=await fixture(t,seed()),r=await open();
  assert.deepEqual(r.publicSettings().toolLimits,{});
  const service=new DesktopApplication(r,{status:'failed',message:'offline',state:{}},()=>{},()=>{});
  assert.equal(await service.request('tools.limit',{name:'browser_read',limit:80}),80);
  assert.equal(r.publicSettings().toolLimits.browser_read,80);
  assert.equal(r.runtimeConfig().toolLimits.browser_read,80);
  await assert.rejects(service.request('tools.limit',{name:'browser_read',limit:0}),/工具调用上限/);
  await assert.rejects(service.request('tools.limit',{name:'browser_read',limit:501}),/工具调用上限/);
  await assert.rejects(service.request('tools.limit',{name:'',limit:10}),/无效工具名称/);
  assert.equal(await service.request('tools.limit',{name:'browser_read',limit:50}),50);
  assert.equal(r.publicSettings().toolLimits.browser_read,undefined);
  await service.request('tools.limit',{name:'browser_click',limit:12});
  const mcpKey='mcp:'+'a'.repeat(64);
  await service.request('tools.limit',{name:'figma_read_frame',limit:1});
  await service.request('tools.limit',{name:mcpKey,limit:50});
  await r.close();
  const reopened=await open();
  assert.deepEqual(reopened.publicSettings().toolLimits,{browser_click:12,figma_read_frame:1,[mcpKey]:50});
});

test('MCP saves retain omitted credentials and remove the encrypted record for an empty object',async t=>{
  const {directory,open}=await fixture(t),r=await open();
  const service=new DesktopApplication(r,{status:'failed',message:'offline',state:{}},()=>{},()=>{});
  const value={id:'mcp-fixture',name:'MCP fixture',type:'stdio',command:'node',args:[],enabled:false};
  const key='mcp:'+value.id;
  const secretRow=()=>sql(directory,db=>db.prepare('SELECT key FROM credentials WHERE key=?').get(key));
  await service.request('mcp.save',{value:{...value,secrets:{TOKEN:'fixture-token'}}});
  await service.request('mcp.save',{value});
  assert.deepEqual(JSON.parse(await r.secret('mcp',value.id)),{TOKEN:'fixture-token'});
  assert.equal(r.publicSettings().mcp[0].hasSecrets,true);
  assert.equal(secretRow()?.key,key);
  await service.request('mcp.save',{value:{...value,name:'Updated fixture',secrets:{}}});
  assert.equal(await r.secret('mcp',value.id),'');
  assert.equal(r.publicSettings().mcp[0].hasSecrets,false);
  assert.equal(r.publicSettings().mcp[0].name,'Updated fixture');
  assert.equal(secretRow(),undefined);
});

test('approvalMode defaults to approval, persists full_access, and rejects invalid values',async t=>{
  const {open}=await fixture(t),r=await open();
  assert.equal(r.publicSettings().approvalMode,'approval');
  await r.editConfig(data=>{data.settings.approvalMode='full_access';});
  assert.equal(r.publicSettings().approvalMode,'full_access');
  await assert.rejects(r.editConfig(data=>{data.settings.approvalMode='invalid';}),/权限模式无效/);
  await r.close();
  const reopened=await open();
  assert.equal(reopened.publicSettings().approvalMode,'full_access');
});

test('DesktopApplication clears active run when state precedes run.end and skill re-import replaces old directory',async t=>{
  const {directory,open}=await fixture(t),r=await open();
  let changedCalls=0;
  const service=new DesktopApplication(r,{status:'ready',message:'',state:{},request:async(_m,a)=>({runId:a.run.runId,taskId:a.run.runId})},()=>{changedCalls++;},()=>{});
  await r.editConfig(data=>{data.settings.models=[{id:'m1',name:'M1',model:'m1',baseURL:'https://example.test/v1',contextWindow:131072}];data.settings.selectedModel='m1';});
  await r.call('newChat',{id:'c1',title:'C1',modelId:'m1',messages:[],traces:[],updated:Date.now()});
  const started=await service.request('chat.send',{chatId:'c1',modelId:'m1',text:'hi',tabId:'t1',tabUrl:'https://example.test/'});
  assert.equal(service.busy,true);
  await service.event({event:'state',state:{running:null}});
  assert.equal(service.busy,true);
  await service.host('run.end',{runId:started.runId});
  assert.equal(service.busy,false);
  assert.ok(changedCalls>0);

  const {copyImportedSkill}=await import('../dist/desktop/skills.js');
  const src=path.join(directory,'sample-skill');
  await mkdir(src,{recursive:true});
  await writeFile(path.join(src,'SKILL.md'),'---\nname: Sample\ndescription: D\n---\nBody');
  const firstDest=await copyImportedSkill(directory,{id:'sample-skill',directory:src});
  await writeFile(path.join(src,'SKILL.md'),'---\nname: Sample\ndescription: D2\n---\nUpdated');
  const secondDest=await copyImportedSkill(directory,{id:'sample-skill',directory:src});
  assert.equal(firstDest,secondDest);
  assert.match(await readFile(path.join(secondDest,'SKILL.md'),'utf8'),/Updated/);
});


test('re-import updates skill resources and metadata while retaining ID and enabled state',async t=>{
  const {directory,open}=await fixture(t),repository=await open();
  const source=path.join(directory,'source-skill');await mkdir(source,{recursive:true});
  await writeFile(path.join(source,'SKILL.md'),'version one');
  let version=1,updates=0;
  const backend={status:'ready',state:{},request:async(method)=>{
    if(method==='skill.inspect')return {id:'inspection-'+version,name:'Sample',description:'v'+version,directory:source,enabled:true};
    if(method==='config.update'){updates++;return true;}throw new Error(method);
  }};
  const service=new DesktopApplication(repository,backend,()=>{},()=>{});
  const id=await service.request('skill.import',{directory:source});
  await repository.editConfig(({settings})=>{settings.skills.find(skill=>skill.id===id).enabled=false;});
  version=2;await writeFile(path.join(source,'SKILL.md'),'version two');await writeFile(path.join(source,'extra.json'),'{}');
  assert.equal(await service.request('skill.import',{directory:source}),id);
  const records=repository.publicSettings().skills;assert.equal(records.length,1);
  assert.equal(records[0].enabled,false);assert.equal(records[0].description,'v2');assert.equal(records[0].sourceDirectory,source);
  assert.equal(await readFile(path.join(records[0].directory,'SKILL.md'),'utf8'),'version two');
  assert.equal(await readFile(path.join(records[0].directory,'extra.json'),'utf8'),'{}');assert.equal(updates,2);
});

test('skill.remove deletes database record and copied skill directory while preserving source directory',async t=>{
  const {directory,open}=await fixture(t),repository=await open();
  const source=path.join(directory,'source-skill');await mkdir(source,{recursive:true});
  await writeFile(path.join(source,'SKILL.md'),'skill body');
  const backend={status:'ready',state:{},request:async(method)=>{
    if(method==='skill.inspect')return {id:'removable-skill',name:'Removable',description:'desc',directory:source,enabled:true};
    if(method==='config.update')return true;throw new Error(method);
  }};
  const service=new DesktopApplication(repository,backend,()=>{},()=>{});
  const id=await service.request('skill.import',{directory:source});
  const copiedDir=repository.publicSettings().skills[0].directory;
  assert.equal(await readFile(path.join(copiedDir,'SKILL.md'),'utf8'),'skill body');

  await service.request('skill.remove',{id});
  assert.equal(repository.publicSettings().skills.length,0);
  await assert.rejects(()=>readdir(copiedDir),{code:'ENOENT'});
  assert.equal(await readFile(path.join(source,'SKILL.md'),'utf8'),'skill body');
});

test('skill.remove never deletes external user directory outside skills/external',async t=>{
  const {directory,open}=await fixture(t),repository=await open();
  const externalUserDir=path.join(directory,'user-original-skill');await mkdir(externalUserDir,{recursive:true});
  await writeFile(path.join(externalUserDir,'SKILL.md'),'keep me');
  await repository.editConfig(data=>{
    data.settings.skills.push({id:'legacy-skill',name:'Legacy',description:'desc',directory:externalUserDir,enabled:true});
  });
  const backend={status:'ready',state:{},request:async(method)=>{
    if(method==='config.update')return true;throw new Error(method);
  }};
  const service=new DesktopApplication(repository,backend,()=>{},()=>{});
  await service.request('skill.remove',{id:'legacy-skill'});
  assert.equal(repository.publicSettings().skills.length,0);
  assert.equal(await readFile(path.join(externalUserDir,'SKILL.md'),'utf8'),'keep me');
});

test('execution.limits persists custom tool-clear thresholds, omits default values and chat.remove cleans ToolResults',async t=>{
  const {directory,open}=await fixture(t),repository=await open();
  const {ToolResults}=await import('../dist/desktop/tool-results.js');
  const toolResults=new ToolResults(path.join(directory,'tool-results'));
  const backend={status:'ready',state:{},request:async(method)=>{
    if(method==='config.update')return true;throw new Error(method);
  }};
  const service=new DesktopApplication(repository,backend,()=>{},()=>{},()=>{},undefined,undefined,toolResults);

  await assert.rejects(service.request('execution.limits',{value:{maxActiveMs:60000,maxModelRequests:50,toolClearTriggerTokens:1000}}),/清理阈值/);
  await service.request('execution.limits',{value:{maxActiveMs:60000,maxModelRequests:50,toolClearTriggerTokens:60000,toolClearKeepRecent:4,toolClearMinTokens:20000}});
  assert.deepEqual(repository.publicSettings().executionLimits,{
    maxActiveMs:60000,maxModelRequests:50,toolClearTriggerTokens:60000,toolClearKeepRecent:4,toolClearMinTokens:20000
  });
  await service.request('execution.limits',{value:{maxActiveMs:60000,maxModelRequests:50,toolClearTriggerTokens:72000,toolClearKeepRecent:6,toolClearMinTokens:16000}});
  assert.deepEqual(repository.publicSettings().executionLimits,{maxActiveMs:60000,maxModelRequests:50});

  const chatId=await service.request('chat.new',{});
  const saved=await toolResults.save(chatId,'figma_node','x'.repeat(10000));
  const slice=await toolResults.read(chatId,saved.ref,{offset:0,limit:500});
  assert.equal(slice.content.length,500);
  await service.request('chat.remove',{id:chatId});
  await assert.rejects(toolResults.read(chatId,saved.ref),/不存在/);
});

test('chat.removeMany deletes selected chats or all chats, cleans ToolResults, and resets activeChat',async t=>{
  const {directory,open}=await fixture(t),repository=await open();
  const {ToolResults}=await import('../dist/desktop/tool-results.js');
  const toolResults=new ToolResults(path.join(directory,'tool-results'));
  const service=new DesktopApplication(repository,{status:'ready',state:{},request:async()=>true},()=>{},()=>{},()=>{},undefined,undefined,toolResults);

  const c1=await service.request('chat.new',{});
  const c2=await service.request('chat.new',{});
  const c3=await service.request('chat.new',{});
  const s1=await toolResults.save(c1,'tool_a','x'.repeat(10000));
  const s3=await toolResults.save(c3,'tool_b','y'.repeat(10000));
  await service.request('chat.select',{id:c1});

  assert.equal(await service.request('chat.removeMany',{ids:[c1,c2]}),2);
  await assert.rejects(toolResults.read(c1,s1.ref),/不存在/);
  const remaining=await service.request('chat.list',{});
  assert.deepEqual(remaining.items.map(item=>item.id),[c3]);
  assert.equal(await repository.call('selection'),c3);

  assert.equal(await service.request('chat.removeMany',{all:true}),1);
  await assert.rejects(toolResults.read(c3,s3.ref),/不存在/);
  assert.equal((await service.request('chat.list',{})).items.length,0);
  assert.equal(await repository.call('selection'),'');
});

test('history deletion uses the service identity and rejects mixed-identity batches atomically',async t=>{
  const {directory,open}=await fixture(t),repository=await open();
  const {ToolResults}=await import('../dist/desktop/tool-results.js');
  const toolResults=new ToolResults(path.join(directory,'tool-results'));
  const service=new DesktopApplication(repository,{status:'ready',state:{},request:async()=>true},()=>{},()=>{},()=>{},undefined,undefined,toolResults);
  const a=await repository.call('profileCreate',{name:'First fixture'});
  const b=await repository.call('profileCreate',{name:'Second fixture'});
  service.setProfileContext(a.id);
  const a1=await service.request('chat.new',{});
  const a2=await service.request('chat.new',{});
  await repository.call('saveTabs',{profileId:a.id,items:[{url:'',chatId:a1},{url:'',chatId:a2}],active:0});
  service.setProfileContext(b.id);
  const b1=await service.request('chat.new',{});
  const retained=await toolResults.save(b1,'fixture','retained');
  service.setProfileContext(a.id);

  await assert.rejects(service.request('chat.remove',{id:b1}),/其他身份/);
  await assert.rejects(service.request('chat.removeMany',{ids:[a1,b1]}),/其他身份/);
  await assert.rejects(service.request('chat.removeMany',{all:true,expectedProfileId:b.id}),/身份已切换/);
  assert.ok(await repository.chat(a1));
  assert.equal(await service.request('chat.remove',{id:a1}),true);
  assert.ok(await repository.chat(a2));
  assert.equal(await service.request('chat.removeMany',{all:true,profileId:b.id}),1);
  assert.equal(await repository.chat(a2),null);
  assert.ok(await repository.chat(b1));
  assert.equal(await repository.call('selection'),b1);
  assert.equal((await toolResults.read(b1,retained.ref)).content,'retained');
  assert.deepEqual((await repository.call('tabItems',{profileId:a.id})).items.map(tab=>tab.chatId),['','']);
});

test('SQLite v3 browser history, bookmarks, and omnibox suggestions persist and validate URLs',async t=>{
  const {open}=await fixture(t),repository=await open();
  await assert.rejects(repository.call('historyRecord',{url:'file:///C:/secret',title:'bad'}),/HTTP/);
  await repository.call('historyRecord',{url:'https://github.com/dv',title:'DV Repo'});
  await repository.call('historyRecord',{url:'https://github.com/dv',title:'DV Repo Updated'});
  const hist=await repository.call('historyList',{query:'dv'});
  assert.equal(hist.items.length,1);
  assert.equal(hist.items[0].visitCount,2);
  assert.equal(hist.items[0].title,'DV Repo Updated');

  const added=await repository.call('bookmarkToggle',{url:'https://github.com/dv',title:'DV Repo'});
  assert.equal(added.bookmarked,true);
  await repository.call('bookmarkSave',{url:'https://github.com/dv',title:'DV Custom Title'});
  assert.equal((await repository.call('bookmarkGet',{url:'https://github.com/dv'})).title,'DV Custom Title');
  const suggest=await repository.call('omniboxSuggest',{query:'github'});
  assert.equal(suggest.bookmarks.length,1);
  assert.equal(suggest.history.length,1);

  const removed=await repository.call('bookmarkToggle',{url:'https://github.com/dv'});
  assert.equal(removed.bookmarked,false);
  assert.equal((await repository.call('bookmarkList',{})).items.length,0);

  const folder=await repository.call('bookmarkFolderCreate',{name:'研发工具'});
  assert.equal(folder.name,'研发工具');
  await repository.call('bookmarkFolderRename',{id:folder.id,name:'常用工具'});
  await repository.call('bookmarkSave',{url:'https://github.com/dv',title:'DV Repo',folderId:folder.id});
  const saved=await repository.call('bookmarkGet',{url:'https://github.com/dv'});
  assert.equal(saved.folderId,folder.id);
  const inFolder=await repository.call('bookmarkList',{folderId:folder.id});
  assert.equal(inFolder.items.length,1);
  assert.ok(inFolder.folders.some(f=>f.id===folder.id&&f.name==='常用工具'));
  await repository.call('bookmarkMove',{id:saved.id,folderId:'other'});
  assert.equal((await repository.call('bookmarkGet',{url:'https://github.com/dv'})).folderId,'other');
  await repository.call('bookmarkFolderRemove',{id:folder.id});
  assert.equal((await repository.call('bookmarkList',{})).folders.some(f=>f.id===folder.id),false);

  await repository.call('historyClear',{});
  assert.equal((await repository.call('historyList',{})).items.length,0);
});

test('chat.send binds explicit continuation to the new run without leaking into a new task',async t=>{
  const {open}=await fixture(t,seed()),repo=await open();
  async function send(text){
    const service=new DesktopApplication(repo,{status:'ready',state:{},request:async(method,args)=>args,stop:async()=>{}},()=>{},()=>{});
    const input=await service.request('chat.send',{chatId:'c',modelId:'m',text});
    const {run,chat}=input;
    const confirmedConstraints=[{source:'ask_user',profileId:run.profileId??'',workspaceKey:run.workspacePath??'',allowedTargetIds:['A']}];
    await service.host('run.checkpoint',{runId:run.runId,sequence:1,chat,run:{...run,status:'failed',confirmedConstraints}});
    await service.interrupted();
    return input;
  }
  await send('start');
  for(const command of ['继续','/continue']){
    const resumed=await send(command);
    assert.equal(resumed.previousTaskState.resumeForRunId,resumed.run.runId);
    assert.deepEqual(resumed.previousTaskState.confirmedConstraints[0].allowedTargetIds,['A']);
  }
  assert.equal((await send('new task')).previousTaskState?.confirmedConstraints,undefined);
});

test('write scope resumes only the adjacent unfinished run on explicit continuation',async t=>{
  const {open}=await fixture(t),repo=await open();
  const chatId=await repo.call('newChat',{id:'scope',modelId:'m',title:'scope',updated:1,messages:[],traces:[]});
  const scope=[{source:'ask_user',allowedTargetIds:['A'],profileId:'',workspaceKey:''}];
  async function start(runId,created){
    const run={runId,chatId,modelId:'m',status:'pending',mode:'craft',created,updated:created,checkpoint:0};
    const chat=await repo.startRun({chatId,modelId:'m',text:'next',run});
    return status=>repo.checkpoint({chat,runId,sequence:1,run:{...run,status,checkpoint:1,confirmedConstraints:scope}});
  }
  await (await start('first',1))('failed');
  const finish=await start('second',2);
  const previous=resumeForRunId=>repo.call('previousTaskState',{chatId,resumeForRunId});
  assert.equal((await previous())?.confirmedConstraints,undefined);
  assert.equal((await previous('wrong'))?.confirmedConstraints,undefined);
  assert.deepEqual((await previous('second')).confirmedConstraints,scope);
  await finish('succeeded');
  await start('third',3);
  assert.equal((await previous('third'))?.confirmedConstraints,undefined);
});

test('previousTaskState persists and restores active visualState across runs',async t=>{
  const {open}=await fixture(t),repository=await open();
  const modelId=repository.publicSettings().models[0]?.id??'m1';
  const chatId=await repository.call('newChat',{id:'chat-visual',modelId,title:'Visual',updated:Date.now(),messages:[],traces:[]});
  const run={
    runId:'run-visual-1',chatId,modelId,status:'running',mode:'craft',created:Date.now(),updated:Date.now(),
    checkpoint:0,timing:{elapsedMs:0,sampledAt:Date.now()},
    visualState:{active:true,profileId:'p1',pageKey:'pk1',pageRevision:2,implRevision:1,fullPageVerifiedRevision:null,verifiedZones:{zoneA:{implRevision:1}},zoneRevisions:{zoneA:1}}
  };
  const chat=await repository.startRun({chatId,modelId,text:'恢复区域',run});
  await repository.checkpoint({chat,runId:run.runId,sequence:1,run:{...run,status:'failed',checkpoint:1,
    verificationPolicy:{mode:'visual',requiredTargetIds:['A']},
    visualTargets:{A:{status:'verified',evidenceRef:'a'},B:{status:'pending'}},
    visualEvidence:{a:{status:'verified',targetId:'A'},b:{status:'compared',targetId:'B'}}}});
  const prev=await repository.call('previousTaskState',{chatId});
  assert.ok(prev?.visualState);
  assert.deepEqual(prev.visualResume.requiredTargetIds,['A']);
  assert.deepEqual(Object.keys(prev.visualResume.targets),['A']);
  assert.deepEqual(Object.keys(prev.visualResume.evidence),['a']);
  assert.equal(prev.visualState.pageKey,'pk1');
  assert.equal(prev.visualState.verifiedZones.zoneA.implRevision,1);
});

test('requireModelKey blocks chat.send and chat.compact until local key or envFallback is configured',async t=>{
  const {directory}=await fixture(t,seed());
  const prevDefault=process.env.DV_AGENT_API_KEY,prevModel=process.env.DV_AGENT_MODEL_KEY_M;
  delete process.env.DV_AGENT_API_KEY;
  delete process.env.DV_AGENT_MODEL_KEY_M;
  const r=new Repository(directory,credentials,v=>v,undefined,true);
  try{
    await r.load();
    const service=new DesktopApplication(r,{status:'ready',state:{},request:async(_,args)=>({runId:args.run?.runId??'r1',summary:'ok'}),stop:async()=>{}},()=>{},()=>{},undefined,undefined,undefined,undefined,undefined,undefined,undefined,undefined,undefined,true);
    await assert.rejects(service.request('chat.send',{chatId:'c',modelId:'m',text:'hi'}),/API Key/);
    await assert.rejects(service.request('chat.compact',{chatId:'c',modelId:'m'}),/API Key/);
    process.env.DV_AGENT_API_KEY='env-fallback-key';
    const started=await service.request('chat.send',{chatId:'c',modelId:'m',text:'hi'});
    assert.ok(started.runId);
    await service.interrupted();
  }finally{
    if(prevDefault===undefined)delete process.env.DV_AGENT_API_KEY;else process.env.DV_AGENT_API_KEY=prevDefault;
    if(prevModel===undefined)delete process.env.DV_AGENT_MODEL_KEY_M;else process.env.DV_AGENT_MODEL_KEY_M=prevModel;
    await r.close().catch(()=>{});
  }
});

test('restart distinguishes a queued call, an interrupted read, and an unacknowledged write',async t=>{
  const input=seed();
  const chat=input['browser-v2.json'].conversations[0];
  const calls=['read','write','queued'].map(id=>({id,type:'function',function:{name:id,arguments:'{}'}}));
  chat.messages=[{role:'assistant',runId:'r',content:null,tool_calls:calls}];
  chat.traces=[
    {id:'read',runId:'r',name:'doc_read',status:'执行中',classification:'readonly'},
    {id:'write',runId:'r',name:'artifact_write',status:'执行中',executionPhase:'submitting'},
  ];
  input['runs.json']={version:1,runs:[{runId:'r',chatId:chat.id,status:'running',undispatchedCallIds:['queued']}]};
  const {open}=await fixture(t,input);
  const repo=await open();
  const repaired=await repo.chat(chat.id);
  assert.equal(repaired.traces[0].resultState,'none');
  assert.match(repaired.messages.find(m=>m.tool_call_id==='queued').content,/未执行/);
  const previous=await repo.call('previousTaskState',{chatId:chat.id});
  assert.deepEqual(previous.uncertainActions.map(action=>action.id),['write']);
});

test('skill.refresh detects unchanged vs modified sourceDirectory and atomically updates imported copy',async t=>{
  const {directory,open}=await fixture(t,seed());
  const sourceDir=path.join(directory,'source-skill');
  await mkdir(path.join(sourceDir,'schemas'),{recursive:true});
  await writeFile(path.join(sourceDir,'SKILL.md'),'---\nname: Demo Skill\ndescription: v1\n---\n# Demo\n','utf8');
  await writeFile(path.join(sourceDir,'schemas','a.json'),'{"v":1}','utf8');

  const r=await open();
  let syncCount=0;
  const backend={
    status:'ready',
    state:{},
    request:async(method,args)=>{
      if(method==='skill.inspect'){
        const md=await readFile(path.join(args.directory,'SKILL.md'),'utf8');
        const desc=(md.match(/description:\s*(.+)/)||[])[1]?.trim()||'';
        return {id:'demo-skill',name:'Demo Skill',description:desc,directory:args.directory,enabled:true};
      }
      if(method==='config.update'){syncCount++;return true;}
      return {};
    },
  };
  const service=new DesktopApplication(r,backend,()=>{},()=>{});
  const importedId=await service.request('skill.import',{directory:sourceDir});
  assert.equal(importedId,'demo-skill');

  // Unchanged source returns updated: false without extra config.sync
  const syncBefore=syncCount;
  const noChange=await service.request('skill.refresh',{id:importedId});
  assert.equal(noChange.updated,false);
  assert.equal(noChange.fileCount,2);
  assert.equal(syncCount,syncBefore);

  // Modify sourceDirectory -> refresh atomically updates copy, digest, and metadata
  await writeFile(path.join(sourceDir,'SKILL.md'),'---\nname: Demo Skill\ndescription: v2\n---\n# Demo\n','utf8');
  await writeFile(path.join(sourceDir,'schemas','a.json'),'{"v":2}','utf8');
  const updated=await service.request('skill.refresh',{id:importedId});
  assert.equal(updated.updated,true);
  assert.notEqual(updated.contentDigest,noChange.contentDigest);
  assert.equal(syncCount,syncBefore+1);

  const saved=r.publicSettings().skills.find(s=>s.id===importedId);
  assert.equal(saved.description,'v2');
  assert.equal(saved.contentDigest,updated.contentDigest);
  assert.equal(await readFile(path.join(saved.directory,'schemas','a.json'),'utf8'),'{"v":2}');
  await r.close();
});

test('checkpoint with checkpointPayload commits compact_checkpoints row with range_digest',async t=>{
  const {directory,open}=await fixture(t,seed());
  const r=await open();
  const chatId='c';
  const run={runId:'run-cp',chatId,modelId:'m',tabId:'t',status:'running',created:100,updated:100,checkpoint:0};
  await r.startRun({chatId,modelId:'m',text:'hello',run});
  const started=await r.chat(chatId);
  started.messages.push({role:'assistant',runId:'run-cp',content:'world'});
  started.compact={upto:1,summary:'auto summary'};
  await r.checkpoint({
    runId:'run-cp',
    sequence:1,
    run:{...run,updated:200},
    chat:started,
    expectedHistoryDigest:'digest-abc',
    checkpointPayload:{
      summarySegments:[{startMsg:0,endMsg:1,trustLevel:'user_provided',text:'auto summary'}],
      evicted:[],
      budget:{input_budget:100000},
      projectionFingerprint:'fp-123',
      cumulativeRefs:[],
    },
  });
  await r.close();
  const row=sql(directory,db=>db.prepare('SELECT chat_id,run_id,upto,range_digest,projection_fingerprint FROM compact_checkpoints WHERE chat_id=?').get(chatId));
  assert.ok(row,'compact_checkpoints row should be persisted');
  assert.equal(row.run_id,'run-cp');
  assert.equal(row.upto,1);
  assert.equal(row.range_digest,'digest-abc');
  assert.equal(row.projection_fingerprint,'fp-123');
});
