import {spawn} from 'node:child_process';
import {createServer} from 'node:net';
import path from 'node:path';
import assert from 'node:assert/strict';
import {mkdir,mkdtemp,readFile,rm} from 'node:fs/promises';
await mkdir('artifacts',{recursive:true});
const profile=await mkdtemp(path.resolve('artifacts/packaged-smoke-'));
const portServer=createServer();
await new Promise(resolve=>portServer.listen(0,'127.0.0.1',resolve));
const port=portServer.address().port;
await new Promise(resolve=>portServer.close(resolve));
const env={...process.env,DV_AGENT_SMOKE:'1',DV_AGENT_DATA_DIR:profile,DV_AGENT_PYTHON:'C:\\missing-python\\python.exe',PATH:path.join(process.env.SystemRoot||'C:\\Windows','System32')};delete env.ELECTRON_RUN_AS_NODE;
const packageDirectory=path.resolve(process.argv[2]??'release/win-unpacked');
const child=spawn(path.join(packageDirectory,'DV-AGENT.exe'),[`--remote-debugging-port=${port}`],{env,windowsHide:true,stdio:'ignore'});
const exited=new Promise(resolve=>child.once('exit',resolve));
let ws;
try {
  let targets;
  for(let i=0;i<100;i++) {
    try {targets=await(await fetch(`http://127.0.0.1:${port}/json/list`)).json();if(targets.some(t=>t.url.startsWith('file:')))break;} catch {}
    await new Promise(resolve=>setTimeout(resolve,100));
  }
  const target=targets?.find(t=>t.url.startsWith('file:'));assert(target,'Packaged panel did not load');
  ws=new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((resolve,reject)=>{ws.addEventListener('open',resolve,{once:true});ws.addEventListener('error',reject,{once:true});});
  let id=0;
  const call=(method,params={})=>new Promise((resolve,reject)=>{
    const requestId=++id;
    const timer=setTimeout(()=>{ws.removeEventListener('message',listener);reject(new Error('CDP timeout'));},5000);
    const listener=event=>{const result=JSON.parse(event.data);if(result.id===requestId){clearTimeout(timer);ws.removeEventListener('message',listener);result.error?reject(new Error(result.error.message)):resolve(result.result);}};
    ws.addEventListener('message',listener);ws.send(JSON.stringify({id:requestId,method,params}));
  });
  let result;
  for (let attempt=0;attempt<50;attempt++) {
    result=await call('Runtime.evaluate',{expression:`({title:document.title,bridge:typeof window.agentBrowser?.invoke,node:typeof require})`,returnByValue:true});
    if(result.result?.value?.bridge==='function' && result.result?.value?.title==='DV-AGENT')break;
    await new Promise(resolve=>setTimeout(resolve,100));
  }
  assert.deepEqual(result.result.value,{title:'DV-AGENT',bridge:'function',node:'undefined'});
  let backend;
  for(let attempt=0;attempt<150;attempt++){
    const state=await call('Runtime.evaluate',{expression:'window.agentBrowser.invoke("state")',awaitPromise:true,returnByValue:true});
    backend=state.result.value?.backend;
    if(backend?.status==='failed')throw new Error(backend.message);
    if(backend?.status==='ready')break;
    await new Promise(resolve=>setTimeout(resolve,100));
  }
  assert.equal(backend?.status,'ready','Bundled Python backend did not become ready');
  const invoke=async(method,args={})=>{
    const response=await call('Runtime.evaluate',{expression:`window.agentBrowser.invoke(${JSON.stringify(method)},${JSON.stringify(args)})`,awaitPromise:true,returnByValue:true});
    if(response.exceptionDetails)throw new Error('Packaged IPC failed: '+method);
    return response.result.value;
  };
  const filesystem=(await invoke('state')).settings.mcp.find(c=>c.id==='builtin-filesystem');
  assert.equal(filesystem.type,'builtin');assert.equal(filesystem.enabled,false);
  assert.equal(filesystem.directory,path.join(profile,'workspace'));
  await invoke('mcp.toggle',{id:filesystem.id,enabled:true});
  let files;
  for(let attempt=0;attempt<150;attempt++){
    files=(await invoke('state')).mcp.find(c=>c.id===filesystem.id);
    if(files.status==='已连接')break;
    if(files.status.startsWith('连接失败'))throw new Error('Bundled Filesystem failed');
    await new Promise(resolve=>setTimeout(resolve,100));
  }
  assert.equal(files.status,'已连接');assert.ok(files.tools.some(t=>t.name==='write_file'));
  await invoke('mcp.toggle',{id:filesystem.id,enabled:false});
  const skills=(await invoke('state')).builtinSkills;
  assert.ok(skills.some(skill=>skill.id==='builtin-figma'&&!skill.error));
  for(const file of ['SKILL.md','registration.js','scripts/server.mjs','scripts/export.js']){
    const resource=path.join(packageDirectory,'resources','skills','builtin','figma',file);
    const installed=path.join(profile,'skills','builtin','figma',file);
    assert.deepEqual(await readFile(installed),await readFile(resource));
  }
  const modelSaved=await call('Runtime.evaluate',{expression:'window.agentBrowser.invoke("model.save",{value:{name:"Packaged fixture",model:"fixture",baseURL:"https://example.test/v1",key:"packaged-fixture-key"}})',awaitPromise:true,returnByValue:true});
  assert.equal(typeof modelSaved.result.value,'string');
  const {DatabaseSync}=await import('node:sqlite');const db=new DatabaseSync(path.join(profile,'dv-agent.sqlite'),{readOnly:true});
  try{const cipher=JSON.parse(db.prepare('SELECT body FROM credentials WHERE key=?').get('model:'+modelSaved.result.value).body);assert.ok(cipher);assert.equal(cipher.includes('packaged-fixture-key'),false);}finally{db.close();}
  await call('Runtime.evaluate',{expression:'window.close()'}).catch(()=>{});
  console.log('Packaged executable passed: panel, Node isolation, bundled Python and Filesystem without external runtimes, encrypted model persistence.');
} finally {
  ws?.close();
  if(child.exitCode===null) child.kill();
  await exited;
  await rm(profile,{recursive:true,force:true,maxRetries:20,retryDelay:100});
}
