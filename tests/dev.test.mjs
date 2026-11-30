import test from 'node:test';
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {createServer} from 'node:http';
import {cp,mkdir,mkdtemp,readFile,writeFile,appendFile,rm,symlink,access} from 'node:fs/promises';
import path from 'node:path';

const root=path.resolve(import.meta.dirname,'..');
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function waitFor(predicate,timeout=30000){
  const end=Date.now()+timeout;let last;
  while(Date.now()<end){try{const result=await predicate();if(result)return result;}catch(error){last=error;}await sleep(100);}
  throw new Error('Development verification timed out',{cause:last});
}
const alive=pid=>{try{process.kill(pid,0);return true;}catch{return false;}};

test('development supervisor refreshes UI, restarts only changed services and shuts down cleanly',{timeout:180000},async()=>{
  await mkdir(path.join(root,'artifacts'),{recursive:true});
  const fixture=await mkdtemp(path.join(root,'artifacts','dev-project-'));
  const request=path.join(fixture,'probe-request.json'),response=path.join(fixture,'probe-response.json');
  let supervisor,output='',requestId=0,release,exited;
  const server=createServer(async(req,res)=>{
    for await(const chunk of req){}
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    res.write('data: '+JSON.stringify({choices:[{delta:{content:'Development fixture'}}]})+'\n\n');
    await new Promise(resolve=>{release=resolve;});
    res.end('data: [DONE]\n\n');
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  try{
    for(const name of ['src','scripts','packages'])await cp(path.join(root,name),path.join(fixture,name),{recursive:true,filter:file=>!file.includes('__pycache__')});
    for(const name of ['package.json','tsconfig.json'])await cp(path.join(root,name),path.join(fixture,name));
    await mkdir(path.join(fixture,'data'),{recursive:true});
    await writeFile(path.join(fixture,'data/models.json'),'[]');
    await symlink(path.join(root,'node_modules'),path.join(fixture,'node_modules'),'junction');
    const mainFile=path.join(fixture,'src/desktop/main.ts');
    const originalMain=await readFile(mainFile,'utf8');
    await writeFile(mainFile,"import {attachProbe} from './dev-probe.js';\n"+originalMain.replace("  await win.loadFile(path.join(__dirname,'../ui/index.html'));","  await win.loadFile(path.join(__dirname,'../ui/index.html'));\n  attachProbe(win,()=>backend.child?.pid);"));
    await writeFile(path.join(fixture,'src/desktop/dev-probe.ts'),`
import {type BrowserWindow} from 'electron';
import {readFile,writeFile} from 'node:fs/promises';
export function attachProbe(win:BrowserWindow,backend:()=>number|undefined){
  let latest=0,working=false,loads=1;
  win.webContents.on('did-finish-load',()=>loads++);
  const timer=setInterval(async()=>{
    if(working||win.isDestroyed())return;working=true;
    try{
      const request=JSON.parse(await readFile(${JSON.stringify(request)},'utf8'));
      if(request.id<=latest)return;latest=request.id;
      let result;
      try{result=request.script?await win.webContents.executeJavaScript(request.script):{pid:process.pid,backend:backend(),loads,guests:win.contentView.children.map(view=>(view as Electron.WebContentsView).webContents.id)};}
      catch(error){result={error:String(error)};}
      await writeFile(${JSON.stringify(response)},JSON.stringify({id:request.id,result}));
    }catch{}finally{working=false;}
  },50);
  win.once('closed',()=>clearInterval(timer));
}
`);
    // Exercise the real signal handler without Windows forcibly terminating Node.
    await appendFile(path.join(fixture,'scripts/dev.mjs'),"\nprocess.on('message',value=>{if(value==='test:interrupt')process.emit('SIGINT');});process.channel?.unref();\n");
    const launch=()=>{
      output='';
      const env={...process.env,DV_AGENT_DATA_DIR:path.join(fixture,'data'),DV_AGENT_PYTHON:path.join(root,'.venv','Scripts','python.exe')};
      delete env.ELECTRON_RUN_AS_NODE;delete env.DV_AGENT_SMOKE;
      supervisor=spawn(process.execPath,[path.join(fixture,'scripts/dev.mjs')],{env,cwd:fixture,stdio:['ignore','pipe','pipe','ipc'],windowsHide:true});
      supervisor.stdout.on('data',chunk=>{output+=chunk;});supervisor.stderr.on('data',chunk=>{output+=chunk;});
      exited=new Promise((resolve,reject)=>{supervisor.once('exit',resolve);supervisor.once('error',reject);});
    };
    const probe=async(script)=>{
      const id=++requestId;await writeFile(request,JSON.stringify({id,script}));
      return waitFor(async()=>{const value=JSON.parse(await readFile(response,'utf8'));if(value.id===id){assert.ok(!value.result?.error,value.result?.error);return {result:value.result};}}).then(value=>value.result);
    };
    const evaluate=probe;
    const readyCount=()=>output.split('开发模式已就绪').length-1;
    launch();await waitFor(()=>readyCount()===1);
    let initial=await probe();assert.ok(initial.backend);
    assert.equal((await evaluate('window.agentBrowser.invoke("state")')).development,true);
    const model=await evaluate(`window.agentBrowser.invoke('model.save',{value:{name:'Development model',model:'fixture',baseURL:'http://127.0.0.1:${server.address().port}/v1',key:'development-fixture-key'}})`);
    await evaluate(`window.agentBrowser.invoke('model.save',{value:{name:'Another model',model:'other-fixture',baseURL:'http://127.0.0.1:${server.address().port}/v1'}})`);
    await evaluate("window.agentBrowser.invoke('side',{open:true})");
    await waitFor(async()=>await evaluate("document.querySelectorAll('[data-model-option]').length")===2);
    await evaluate(`document.getElementById('prompt').value='keep this draft';document.getElementById('chat-model').click();document.querySelector('[data-model-option]').click()`);
    await appendFile(path.join(fixture,'src/ui/style.css'),'\n/* development refresh fixture */\n');
    await waitFor(async()=> (await probe()).loads>initial.loads);
    await waitFor(async()=> await evaluate("document.getElementById('prompt').value")==='keep this draft');
    const refreshed=await probe();assert.equal(refreshed.pid,initial.pid);assert.equal(refreshed.backend,initial.backend);assert.deepEqual(refreshed.guests,initial.guests);
    assert.equal(await evaluate("document.getElementById('chat-model').dataset.modelId"),model);
    await writeFile(path.join(fixture,'src/ui/dev-added.js'),'// added file\n');
    await waitFor(async()=>{await access(path.join(fixture,'dist/ui/dev-added.js'));return true;});
    await rm(path.join(fixture,'src/ui/dev-added.js'));
    await waitFor(async()=>{try{await access(path.join(fixture,'dist/ui/dev-added.js'));return false;}catch{return true;}});
    await appendFile(path.join(fixture,'packages/ai/dv_agent/__init__.py'),'\n# development restart fixture\n');
    await waitFor(async()=>{const value=await probe();return value.backend&&value.backend!==initial.backend;});
    assert.equal((await probe()).pid,initial.pid);
    await waitFor(async()=> (await evaluate('window.agentBrowser.invoke("state")')).backend.status==='ready');
    const beforeError=await readFile(mainFile,'utf8');
    await appendFile(mainFile,"\nconst developmentTypeError: number = 'invalid';\n");
    await waitFor(()=>output.includes('编译失败，保留当前应用'));
    assert.equal((await probe()).pid,initial.pid);
    await writeFile(mainFile,beforeError);
    await waitFor(()=>readyCount()===2);initial=await probe();
    assert.equal(await evaluate("document.getElementById('prompt').value"),'keep this draft');
    assert.equal(await evaluate("document.getElementById('chat-model').dataset.modelId"),model);
    await writeFile(path.join(fixture,'src/desktop/dev-added.ts'),'export const developmentAdded = true;\n');
    await waitFor(()=>readyCount()===3);await access(path.join(fixture,'dist/desktop/dev-added.js'));
    await rm(path.join(fixture,'src/desktop/dev-added.ts'));
    await waitFor(()=>readyCount()===4);
    await assert.rejects(access(path.join(fixture,'dist/desktop/dev-added.js')));
    // A real streamed task prevents all pending update kinds from being applied.
    const chat=await evaluate("window.agentBrowser.invoke('chat.new')");
    await evaluate(`window.agentBrowser.invoke('chat.send',{chatId:${JSON.stringify(chat)},modelId:${JSON.stringify(model)},text:'Development task'})`);
    await waitFor(()=>release);
    await waitFor(async()=>!!(await evaluate('window.agentBrowser.invoke("state")')).running);
    const busy=await probe();
    await appendFile(path.join(fixture,'src/ui/style.css'),'\n/* deferred refresh */\n');
    await appendFile(path.join(fixture,'packages/ai/dv_agent/__init__.py'),'\n# deferred restart\n');
    await appendFile(mainFile,'\n// deferred desktop restart\n');
    await waitFor(()=>output.includes('AI 任务进行中'));
    const deferred=await probe();assert.equal(deferred.pid,busy.pid);assert.equal(deferred.backend,busy.backend);assert.equal(deferred.loads,busy.loads);
    release();await waitFor(()=>readyCount()===5);
    const restarted=await probe();assert.notEqual(restarted.pid,busy.pid);assert.notEqual(restarted.backend,busy.backend);
    await waitFor(async()=>await evaluate("document.getElementById('prompt').value")==='keep this draft');
    assert.equal((await evaluate('window.agentBrowser.invoke("state")')).activeChat,chat);
    // A second supervisor must fail visibly instead of attaching to the first app.
    const second=spawn(process.execPath,[path.join(fixture,'scripts/dev.mjs')],{cwd:fixture,env:{...process.env,DV_AGENT_DATA_DIR:path.join(fixture,'data')},stdio:['ignore','pipe','pipe'],windowsHide:true});
    let blocked='';second.stdout.on('data',chunk=>{blocked+=chunk;});second.stderr.on('data',chunk=>{blocked+=chunk;});
    assert.equal(await new Promise(resolve=>second.once('exit',resolve)),1);assert.match(blocked,/已有 DV-AGENT 实例/);
    supervisor.send('test:interrupt');assert.equal(await exited,0);
    await waitFor(()=>!alive(restarted.pid)&&!alive(restarted.backend));
    // A failed initial compile also recovers without restarting the command.
    await appendFile(mainFile,"\nconst initialCompileError: number = 'invalid';\n");
    launch();await waitFor(()=>output.includes('编译失败，等待源码修复'));
    await writeFile(mainFile,beforeError);await waitFor(()=>readyCount()===1);
    const final=await probe();
    await evaluate("setTimeout(()=>window.agentBrowser.invoke('window',{action:'close'}),100);true");
    assert.equal(await exited,0);await waitFor(()=>!alive(final.pid)&&!alive(final.backend));
  }catch(error){console.error(output);throw error;}
  finally{
    release?.();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));
    if(supervisor?.exitCode===null){supervisor.send('test:interrupt');await Promise.race([exited,sleep(25000)]);}
    assert.equal(path.dirname(fixture),path.join(root,'artifacts'));
    await rm(fixture,{recursive:true,force:true,maxRetries:20,retryDelay:100});
  }
});
