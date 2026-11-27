import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,rm,writeFile,readFile,mkdir} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {createServer} from 'node:http';
import {spawn} from 'node:child_process';
import {Repository} from '../dist/desktop/repository.js';
import {DesktopApplication} from '../dist/desktop/application.js';
import {BackendBridge} from '../dist/desktop/backend.js';
import {DesktopHost} from '../dist/desktop/host.js';
import {browserTools} from '../dist/desktop/browser-tools.js';
import electron from 'electron';
import {createHash} from 'node:crypto';
import {filesystemRuntime,initializeFilesystem,FILESYSTEM_ID} from '../dist/desktop/filesystem.js';

const wait=async(fn)=>{for(let i=0;i<400;i++){if(await fn())return;await new Promise(resolve=>setTimeout(resolve,25));}throw new Error('Backend test timed out');};
const sse=(res,delta)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta}]})+'\r\n\r\ndata: [DONE]\r\n\r\n');};
async function http(t,handler){const server=createServer(handler);await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));t.after(()=>{server.closeAllConnections();server.close();});return 'http://127.0.0.1:'+server.address().port;}
async function fixture(t,options={},prepareRuntime){
  const directory=await mkdtemp(path.join(tmpdir(),'dv-python-test-'));
  let mutations=0;
  const tabs={active:'first',get(id='first'){assert.equal(id,'first');return {id:'first',revision:1,view:{webContents:{getURL:()=> 'https://example.test/',executeJavaScriptInIsolatedWorld:async()=>{mutations++;return true;}}}};}};
  let bridge;
  const host=new DesktopHost(tabs,()=>{},(runId,waiting)=>{if(bridge.status==='ready')void bridge.request('run.permission',{runId,waiting}).catch(()=>{});},id=>repository.publicSettings().mcp.some(c=>c.id===id&&c.enabled));
  const hostCall=async(method,args)=>{
    if(method==='secret.encrypt')return Buffer.from('fixture:'+args.value).toString('base64');
    if(method==='secret.decrypt'){const value=Buffer.from(args.value,'base64').toString();if(!value.startsWith('fixture:'))throw new Error('Invalid test cipher');return value.slice(8);}
    const result=await host.execute(method,args);if(method==='run.end')await bridge.host(method,args);return result;
  };
  const repository=new Repository(directory,{encrypt:value=>hostCall('secret.encrypt',{value}),decrypt:value=>hostCall('secret.decrypt',{value})},prepareRuntime);await repository.load();
  let transport;
  transport=new BackendBridge({root:process.cwd(),profile:directory,packaged:false,resources:'',tools:browserTools,
    config:()=>repository.runtimeConfig(),host:(method,args)=>method.startsWith('credential.')||method==='run.checkpoint'?bridge.host(method,args):hostCall(method,args),
    event:event=>{void bridge.event(event);},changed:()=>{if(transport.status==='failed'){host.reset();void bridge.interrupted();}},
    ...(process.env.DV_AGENT_BACKEND_EXE?{command:[process.env.DV_AGENT_BACKEND_EXE]}:{}),...options});
  bridge=new DesktopApplication(repository,transport,()=>{},()=>host.reset(),id=>host.revokeMcp(id));
  t.after(async()=>{await bridge.stop();await repository.close();await rm(directory,{recursive:true,force:true,maxRetries:20,retryDelay:100});});
  await bridge.start();
  return {bridge,host,tabs,directory,repository,transport,mutations:()=>mutations};
}
async function inspect(bridge){const state=await bridge.snapshot();return {...state,runs:(await bridge.repository.listRuns()).items,chats:await Promise.all((await bridge.repository.listChats()).items.map(c=>bridge.repository.chat(c.id)))};}
async function configure(bridge,base,key='fixture-key'){
  const modelId=await bridge.request('model.save',{value:{name:'Test',baseURL:base,model:'fixture',key}});
  const chatId=await bridge.request('chat.new');return {modelId,chatId};
}

test('Python invokes bundled Filesystem only after permission and saves a browser report',async t=>{
  const f=await fixture(t,{},config=>filesystemRuntime(config,electron,path.resolve('dist/mcp/filesystem')));
  await initializeFilesystem(f.repository);
  await f.bridge.request('mcp.toggle',{id:FILESYSTEM_ID,enabled:true});
  await wait(async()=>f.transport.state.mcp.find(s=>s.id===FILESYSTEM_ID)?.status==='已连接');
  const config=f.repository.publicSettings().mcp.find(s=>s.id===FILESYSTEM_ID),report=path.join(config.directory,'report.md');
  const tools=f.transport.state.mcp.find(s=>s.id===FILESYSTEM_ID).tools;
  const alias='mcp_'+createHash('sha256').update(FILESYSTEM_ID).digest('hex').slice(0,12)+'_'+tools.findIndex(t=>t.name==='write_file');
  let requests=0;
  const base=await http(t,async(req,res)=>{
    let raw='';for await(const c of req)raw+=c;const data=JSON.parse(raw);requests++;
    if(requests===1)sse(res,{tool_calls:[{index:0,id:'read',function:{name:'browser_read',arguments:'{}'}}]});
    else if(requests===2){assert.ok(data.tools.some(t=>t.function.name===alias));sse(res,{tool_calls:[{index:0,id:'save',function:{name:alias,arguments:JSON.stringify({path:report,content:'# Browser report\nSaved from browser context.'})}}]});}
    else sse(res,{content:'报告已保存'});
  });
  const ids=await configure(f.bridge,base);
  await f.bridge.request('chat.send',{...ids,text:'Read this page and save a report',tabId:'first'});
  await wait(()=>f.host.permission);
  await assert.rejects(readFile(report));
  await assert.rejects(f.bridge.request('mcp.toggle',{id:FILESYSTEM_ID,enabled:false}),/停止/);
  f.host.answer(f.host.permission.id,'deny');
  await wait(async()=>(await inspect(f.bridge)).runs[0]?.status==='succeeded');
  await assert.rejects(readFile(report));
  requests=0;
  await f.bridge.request('chat.send',{...ids,text:'Read and save again',tabId:'first'});
  await wait(()=>f.host.permission);f.host.answer(f.host.permission.id,'session');
  await wait(async()=>(await inspect(f.bridge)).runs[0]?.status==='succeeded');
  assert.match(await readFile(report,'utf8'),/Browser report/);
  await f.bridge.request('mcp.toggle',{id:FILESYSTEM_ID,enabled:false});
  assert.equal(f.transport.state.mcp.find(s=>s.id===FILESYSTEM_ID).status,'未连接');
});

test('NDJSON handles fragmented UTF-8 and out-of-order responses; timeout and exit reject pending requests',async t=>{
  const {bridge}=await fixture(t,{command:[process.execPath,path.resolve('tests/backend-fixture.cjs')]});
  const [first,second]=await Promise.all([bridge.request('echo',{text:'你好',delay:15}),bridge.request('echo',{text:'世界'})]);
  assert.equal(first.text,'你好');assert.equal(second.text,'世界');
  await assert.rejects(bridge.request('never',{},20),/超时/);
  const pending=bridge.request('never');bridge.child.kill();await assert.rejects(pending,/退出|断开/);
});

test('incompatible protocol is rejected before ready',async t=>{
  await assert.rejects(fixture(t,{command:[process.execPath,path.resolve('tests/backend-fixture.cjs'),'bad-version']}),/协议|退出/);
});

test('Python agent streams Chinese, uses original tab, requests permission and persists runId/default/ciphertext',async t=>{
  let requests=0,received='';
  const base=await http(t,async(req,res)=>{let raw='';for await(const c of req)raw+=c;const data=JSON.parse(raw);assert.equal(req.headers.authorization,'Bearer fixture-key');requests++;
    if(requests<3)sse(res,{tool_calls:[{index:0,id:'call'+requests,function:{name:'browser_scroll',arguments:JSON.stringify({pixels:100})}}]});
    else sse(res,{content:'完成：你好'});
  });
  const f=await fixture(t);const ids=await configure(f.bridge,base);
  const result=await f.bridge.request('chat.send',{...ids,text:'scroll',tabId:'first'});assert.ok(result.runId);
  f.tabs.active='second';await wait(async()=>f.host.permission);assert.equal(f.mutations(),0);f.host.answer(f.host.permission.id,'session');
  await wait(async()=>(await inspect(f.bridge)).runs[0]?.status==='succeeded');
  assert.equal(f.mutations(),2);assert.equal(requests,3);assert.equal((await inspect(f.bridge)).chats[0].messages.at(-1).content,'完成：你好');
  assert.equal(f.repository.publicSettings().selectedModel,ids.modelId);assert.equal(await f.repository.secret('model',ids.modelId),'fixture-key');
  assert.equal((await readFile(path.join(f.directory,'dv-agent.sqlite'))).includes(Buffer.from('fixture-key')),false);
  await f.bridge.stop();await f.bridge.start();assert.equal((await inspect(f.bridge)).runs[0].runId,result.runId);assert.equal((await inspect(f.bridge)).settings.models[0].hasKey,true);
});

test('denial and cancellation prevent browser mutations and clear authorization',async t=>{
  const base=await http(t,async(req,res)=>{let raw='';for await(const c of req)raw+=c;const data=JSON.parse(raw);if(data.messages.some(m=>m.role==='tool'))sse(res,{content:'已结束'});else sse(res,{tool_calls:[{index:0,id:'call',function:{name:'browser_scroll',arguments:'{"pixels":10}'}}]});});
  const f=await fixture(t);const ids=await configure(f.bridge,base);
  await f.bridge.request('chat.send',{...ids,text:'scroll',tabId:'first'});await wait(async()=>f.host.permission);f.host.answer(f.host.permission.id,'deny');await wait(async()=>!(await inspect(f.bridge)).running);
  assert.equal(f.mutations(),0);assert.equal((await inspect(f.bridge)).chats[0].traces[0].status,'失败');
  const chatId=await f.bridge.request('chat.new');await f.bridge.request('chat.send',{modelId:ids.modelId,chatId,text:'scroll',tabId:'first'});
  await wait(async()=>f.host.permission);await f.bridge.request('chat.stop');await wait(async()=>!(await inspect(f.bridge)).running);
  assert.equal(f.host.permission,undefined);assert.equal(f.mutations(),0);assert.equal((await inspect(f.bridge)).runs[0].status,'cancelled');
  await assert.rejects(f.host.execute('browser.run',{runId:'expired',name:'browser_scroll',args:{pixels:10}}),/失效/);
});

test('model errors expose safe provider code, never raw response or key',async t=>{
  const base=await http(t,(req,res)=>{res.writeHead(404,{'Content-Type':'application/json'});res.end(JSON.stringify({error:{code:'ModelNotOpen',message:'fixture-key confidential provider body'}}));});
  const {bridge}=await fixture(t);const {modelId}=await configure(bridge,base);
  await assert.rejects(bridge.request('model.test',{id:modelId}),error=>error.message.includes('ModelNotOpen')&&!error.message.includes('fixture-key')&&!error.message.includes('confidential'));
});

test('failed pre-tool checkpoint stops execution before browser mutation',async t=>{
  const base=await http(t,async(req,res)=>{for await(const _ of req){}sse(res,{tool_calls:[{index:0,id:'write',function:{name:'browser_scroll',arguments:'{"pixels":20}'}}]});});
  const f=await fixture(t);const ids=await configure(f.bridge,base);
  const checkpoint=f.repository.checkpoint.bind(f.repository);
  f.repository.checkpoint=async args=>{if(args.chat.traces.some(t=>t.status==='执行中'))throw new Error('Injected disk failure');return checkpoint(args);};
  await f.bridge.request('chat.send',{...ids,text:'scroll',tabId:'first'});
  await wait(async()=>f.bridge.status==='stopped');await wait(async()=>(await inspect(f.bridge)).runs[0]?.status==='interrupted');
  assert.equal(f.mutations(),0);assert.equal(f.host.permission,undefined);assert.match(f.bridge.message,/disk failure/);
});

test('restart after hard exit recovers interrupted run and does not replay browser writes',async t=>{
  const base=await http(t,async(req,res)=>{for await(const _ of req){}sse(res,{tool_calls:[{index:0,id:'write',function:{name:'browser_scroll',arguments:'{"pixels":20}'}}]});});
  const f=await fixture(t);const ids=await configure(f.bridge,base);
  const run=await f.bridge.request('chat.send',{...ids,text:'scroll',tabId:'first'});await wait(async()=>f.host.permission);
  f.bridge.child.kill();await wait(async()=>f.bridge.status==='failed');assert.equal(f.host.permission,undefined);
  await f.bridge.start();assert.equal((await inspect(f.bridge)).runs[0].runId,run.runId);assert.equal((await inspect(f.bridge)).runs[0].status,'interrupted');assert.equal(f.mutations(),0);
  assert.ok((await inspect(f.bridge)).chats[0].messages.some(m=>m.role==='tool'&&m.tool_call_id==='write'));
});

test('Python skill reader and real stdio/HTTP MCP work through the runtime',async t=>{
  const f=await fixture(t);
  const skillDir=path.join(f.directory,'skill');await mkdir(skillDir);await writeFile(path.join(skillDir,'SKILL.md'),'---\nname: guide\ndescription: Test guide\n---\nUse echo for this task.');
  const skillId=await f.bridge.request('skill.import',{directory:skillDir});assert.match(await f.bridge.request('skill.read',{id:skillId}),/Use echo/);
  const pidFile=path.join(f.directory,'mcp.pid');
  const stdio=await f.bridge.request('mcp.save',{value:{name:'stdio',type:'stdio',enabled:false,command:process.execPath,args:[path.resolve('tests/mcp-fixture.cjs'),'--pid-file',pidFile]}});
  assert.equal((await f.bridge.request('mcp.test',{id:stdio})).tools[0].name,'echo');
  await f.bridge.request('mcp.toggle',{id:stdio,enabled:true});await wait(async()=>(await inspect(f.bridge)).mcp.find(c=>c.id===stdio)?.status==='已连接');
  const child=spawn(process.execPath,['tests/mcp-fixture.cjs','--http'],{stdio:['ignore','pipe','ignore'],windowsHide:true});t.after(()=>child.kill());
  const url=await new Promise((resolve,reject)=>{let raw='';child.stdout.on('data',chunk=>{raw+=chunk;if(raw.includes('\n'))resolve(raw.trim());});child.once('error',reject);setTimeout(()=>reject(new Error('MCP fixture timeout')),10000).unref();});
  const httpId=await f.bridge.request('mcp.save',{value:{name:'http',type:'http',url,enabled:false}});assert.equal((await f.bridge.request('mcp.test',{id:httpId})).tools[0].name,'echo');
  let n=0;
  const base=await http(t,async(req,res)=>{let raw='';for await(const c of req)raw+=c;const data=JSON.parse(raw);n++;
    if(n===1)sse(res,{tool_calls:[{index:0,id:'skill',function:{name:'skill_read',arguments:JSON.stringify({id:skillId})}}]});
    else if(n===2){assert.match(data.messages.at(-1).content,/Use echo/);const tool=data.tools.find(t=>t.function.name.startsWith('mcp_'));sse(res,{tool_calls:[{index:0,id:'mcp',function:{name:tool.function.name,arguments:'{"text":"working"}'}}]});}
    else{assert.match(data.messages.at(-1).content,/fixture:working/);sse(res,{content:'完成'});}
  });
  const ids=await configure(f.bridge,base);await f.bridge.request('chat.send',{...ids,text:'use skill',tabId:'first'});
  await wait(async()=>f.host.permission);assert.equal(f.host.permission.scope,'mcp:'+stdio);f.host.answer(f.host.permission.id,'once');
  await wait(async()=>(await inspect(f.bridge)).runs[0]?.status==='succeeded');assert.equal((await inspect(f.bridge)).chats[0].traces.length,2);
  const mcpPid=Number(await readFile(pidFile,'utf8'));
  f.bridge.child.kill();await wait(async()=>f.bridge.status==='failed');
  await wait(async()=>{try{process.kill(mcpPid,0);return false;}catch{return true;}});
});
