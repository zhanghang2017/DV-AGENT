const {app,BrowserWindow,dialog}=require('electron');
const {createServer}=require('node:http');
const {readFile}=require('node:fs/promises');
const path=require('node:path');
const assert=require('node:assert/strict');

if(!process.env.DV_AGENT_DATA_DIR)throw new Error('Run through run-smoke.mjs --delivery');
app.setPath('userData',process.env.DV_AGENT_DATA_DIR);
app.disableHardwareAcceleration();
const items=[
  {id:'report',requirement:'Framework summary',required:true,extension:'.md'},
  {id:'data',requirement:'Clean rows',required:true,extension:'.csv'},
  {id:'binary',requirement:'Binary export',required:true},
];
const report='# Framework summary\n\nVersion 2 is available.';
const documents={
  report:{id:'report',name:'summary.md',content:report},
  data:{id:'data',name:'rows.csv',content:'name,count\nexample,2'},
  binary:{id:'binary',name:'raw.bin'},
};
const wait=async(fn,label)=>{
  for(let attempt=0;attempt<400;attempt++){
    const value=await fn();
    if(value)return value;
    await new Promise(resolve=>setTimeout(resolve,50));
  }
  throw new Error('Timed out waiting for '+label);
};
let base;
const server=createServer(async(req,res)=>{
  if(req.url!=='/v1/chat/completions')return res.end('<title>Local fixture</title>');
  let raw='';
  for await(const chunk of req)raw+=chunk;
  const {messages,tools}=JSON.parse(raw);
  const results=new Map(messages.filter(m=>m.role==='tool').map(m=>[m.tool_call_id,m.content]));
  const names=new Set(tools.map(tool=>tool.function.name));
  const send=delta=>{
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    res.end('data: '+JSON.stringify({choices:[{delta}]})+'\n\ndata: [DONE]\n\n');
  };
  const batch=(...entries)=>send({tool_calls:entries.map(([id,name,args],index)=>({index,id,function:{name,arguments:JSON.stringify(args)}}))});
  if(!results.has('question'))return batch(['question','ask_user',{question:'Select scope',options:[{id:'all',label:'Full research'},{id:'brief',label:'Summary'}]}]);
  if(!results.has('requirements')){
    assert.equal(JSON.parse(results.get('question')).customText,'md格式');
    assert.equal(names.has('artifact_submit'),false);
    return batch(['requirements','task_state_update',{deliverables:items}]);
  }
  if(!results.has('submit-binary')){
    assert.equal(names.has('workspace_exec'),false);
    return batch(
      ['write-report','artifact_write',{name:documents.report.name,content:documents.report.content}],
      ['write-csv','artifact_write',{name:documents.data.name,content:documents.data.content}],
      ['write-bin','artifact_write',{name:documents.binary.name,content:'AP+A',encoding:'base64'}],
      ...Object.values(documents).map(({id,name})=>['submit-'+id,'artifact_submit',{id,name}]),
    );
  }
  return send({content:'The requested files have been submitted.'});
});
server.listen(0,'127.0.0.1',()=>{
  base='http://127.0.0.1:'+server.address().port;
  require('../dist/desktop/main.js');
});
const deadline=setTimeout(()=>{console.error('Delivery smoke timed out');app.exit(1);},45000);
app.whenReady().then(async()=>{
  const win=await wait(()=>BrowserWindow.getAllWindows()[0],'main window');
  const evaluate=code=>win.webContents.executeJavaScript(code);
  const invoke=(method,args={})=>evaluate(`window.agentBrowser.invoke(${JSON.stringify(method)},${JSON.stringify(args)})`);
  await wait(()=>evaluate('!!window.agentBrowser').catch(()=>false),'desktop bridge');
  await wait(async()=>(await invoke('state')).backend.status==='ready','backend');
  const modelId=await invoke('model.save',{value:{name:'Delivery fixture',baseURL:base+'/v1',model:'fixture',key:'fixture'}});
  await invoke('navigate',{url:base+'/fixture'});
  assert.equal(await evaluate('document.querySelector("#sandbox-ready-note").hidden'),true);
  assert.equal(await evaluate('!!document.querySelector("#section-tools #sandbox-initialize, #section-tools #sandbox-status, #section-tools #sandbox-check")'),false);
  if(process.env.DV_AGENT_TEST_MODAL==='1')assert.equal((await invoke('state')).sandboxPreparation,undefined);
  await invoke('side',{open:true});
  if(process.env.DV_AGENT_TEST_MODAL==='1'){
    await wait(async()=>(await invoke('state')).sandboxPreparation?.available,'Modal auto-initialization on AI open');
    await invoke('side.resize',{width:320,commit:true});
    const readyNote=`(()=>{
      const note=document.querySelector('#sandbox-ready-note');
      const modelNote=note.previousElementSibling;
      const panel=document.querySelector('#ai-panel');
      const bounds=note.getBoundingClientRect();
      const modelBounds=modelNote.getBoundingClientRect();
      const panelBounds=panel.getBoundingClientRect();
      return !note.hidden&&note.textContent==='沙箱环境就绪'&&bounds.height>0&&
        modelNote.textContent==='由你选择的模型提供服务'&&bounds.top===modelBounds.top&&
        bounds.left>modelBounds.right&&bounds.right<=panelBounds.right;
    })()`;
    await wait(()=>evaluate(readyNote),'sandbox ready note in sidebar');
    await invoke('ai.float',{open:true});
    const floating=await wait(()=>BrowserWindow.getAllWindows().find(window=>window!==win),'floating AI panel');
    floating.setSize(340,460);
    await wait(()=>floating.webContents.executeJavaScript(readyNote).catch(()=>false),'sandbox ready note in floating panel');
    await invoke('ai.float',{open:false,dock:true});
  }else{
    assert.equal(await evaluate('document.querySelector("#sandbox-ready-note").hidden'),true);
  }
  const {runId}=await invoke('chat.send',{modelId,text:'Research frontend frameworks and deliver the requested files.',mode:'craft'});
  const poll=async()=>{
    const state=await invoke('state');
    for(const permission of state.pendingPermissions)await invoke('permission',{id:permission.id,choice:'once'});
    return invoke('run.get',{runId});
  };
  const interaction=await wait(async()=>(await poll())?.pendingInteraction,'format question');
  await invoke('run.interaction.respond',{runId,interactionId:interaction.id,response:{selectedIds:['all'],customText:'md格式'}});
  const finished=await wait(async()=>{
    const run=await poll();
    return ['succeeded','failed','cancelled'].includes(run?.status)&&run;
  },'completion');
  assert.equal(finished.executionOutcome,'completed',JSON.stringify(finished));
  assert.deepEqual(finished.deliverySummary,{published:3,missing:[]});
  assert.deepEqual(finished.artifacts.map(a=>a.displayName),['summary.md','rows.csv','raw.bin']);
  assert.equal(await readFile(finished.artifacts[0].path,'utf8'),report);
  assert.deepEqual(await readFile(finished.artifacts[2].path),Buffer.from([0,255,128]));
  const saved=await invoke('chat.get',{id:finished.chatId});
  assert.deepEqual(saved.turnRuns.find(run=>run.runId===runId).deliverySummary,finished.deliverySummary);
  const output=path.join(process.env.DV_AGENT_DATA_DIR,'saved-copy.md');
  dialog.showSaveDialog=async(_window,options)=>{
    assert.equal(options.defaultPath,'summary.md');
    return {canceled:false,filePath:output};
  };
  await wait(()=>evaluate('document.querySelectorAll("[data-artifact-save]").length===3'),'file cards');
  await evaluate('document.querySelector("[data-artifact-save]").click()');
  await wait(()=>readFile(output,'utf8').catch(()=>null),'saved copy');
  assert.equal(await readFile(output,'utf8'),report);
  await evaluate('document.querySelector("[data-artifact-preview]").click()');
  await wait(async()=>(await invoke('state')).tabs.some(tab=>tab.url?.startsWith('artifact://')),'artifact preview tab');
  console.log('Generic delivery smoke passed.');
  app.once('will-quit',()=>clearTimeout(deadline));
  server.closeAllConnections();server.close();app.quit();
}).catch(error=>{console.error(error);clearTimeout(deadline);server.closeAllConnections();server.close();app.exit(1);});
