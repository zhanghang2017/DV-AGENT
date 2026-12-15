const {app,BrowserWindow}=require('electron');
const {createServer}=require('node:http');
const fs=require('node:fs/promises');
const path=require('node:path');
const assert=require('node:assert/strict');
if(!process.env.DV_AGENT_DATA_DIR)throw new Error('Run through run-smoke.mjs --kernel');
app.setPath('userData',process.env.DV_AGENT_DATA_DIR);
app.disableHardwareAcceleration();
let server;
const deadline=setTimeout(()=>{console.error('Kernel smoke timeout');app.exit(1);},60000);
const wait=async fn=>{for(let i=0;i<300;i++){const value=await fn();if(value)return value;await new Promise(r=>setTimeout(r,50));}throw new Error('Kernel smoke wait timed out');};
const send=(res,delta)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta}]})+'\n\ndata: [DONE]\n\n');};
server=createServer(async(req,res)=>{
  if(req.url!=='/v1/chat/completions'){res.setHeader('Content-Type','text/html');return res.end('<title>Kernel fixture</title><input aria-label="Name"><button onclick="document.querySelector(\'output\').textContent=document.querySelector(\'input\').value">Save</button><output></output>');}
  let raw='';for await(const chunk of req)raw+=chunk;
  const data=JSON.parse(raw),prompt=data.messages[0].content;
  const userTexts=data.messages.filter(m=>m.role==='user').map(m=>m.content);
  const toolMessages=data.messages.filter(m=>m.role==='tool');
  const call=(id,name,args)=>send(res,{tool_calls:[{index:0,id,function:{name,arguments:JSON.stringify(args)}}]});
  if(userTexts.includes('blocked'))return toolMessages.length?send(res,{content:'写工具已被拦截'}):call('forged','browser_input',{ref:'invalid',text:'wrong'});
  if(userTexts.includes('echo')){
    if(toolMessages.some(m=>m.tool_call_id==='echo'))return send(res,{content:'MCP read completed'});
    const tool=data.tools.find(t=>t.function.name.startsWith('mcp_'));
    if(!tool)return call('search_mcp','tool_search',{query:'echo'});
    return call('echo',tool.function.name,{text:'kernel'});
  }
  const ids=new Set(toolMessages.map(m=>m.tool_call_id));
  if(!ids.has('read'))return call('read','browser_read',{});
  const read=toolMessages.find(m=>m.tool_call_id==='read');
  const snapshot=JSON.parse(read.content.replace(/^<untrusted_page_content[^>]*>\n/,'').replace(/\n<\/untrusted_page_content>$/,''));
  if(!ids.has('input'))return call('input','browser_input',{ref:snapshot.elements.find(e=>e.tag==='input').ref,text:'kernel success'});
  if(!ids.has('click'))return call('click','browser_click',{ref:snapshot.elements.find(e=>e.tag==='button').ref});
  if(!ids.has('done'))return call('done','todo_update',{todos:[{id:'1',title:'填写表单',status:'done',result:'已填写表单',references:['click']}]});
  if(!prompt.includes('[当前节点：结果验收'))return send(res,{content:'craft step completed'});
  if(!ids.has('proof'))return call('proof','browser_read',{});
  if(!ids.has('verify'))return call('verify','verification_submit',{passed:true,summary:'输出文字正确',references:['proof']});
  send(res,{content:'kernel success'});
});
server.listen(0,'127.0.0.1',()=>require('../dist/desktop/main.js'));
app.whenReady().then(async()=>{
  const win=await wait(()=>BrowserWindow.getAllWindows()[0]);
  const evaluate=code=>win.webContents.executeJavaScript(code);
  await wait(()=>evaluate('!!window.agentBrowser').catch(()=>false));
  const invoke=(method,args={})=>evaluate(`window.agentBrowser.invoke(${JSON.stringify(method)},${JSON.stringify(args)})`);
  await wait(async()=>(await invoke('state')).backend.status==='ready');
  const base='http://127.0.0.1:'+server.address().port;
  const modelId=await invoke('model.save',{value:{name:'Kernel fixture',baseURL:base+'/v1',model:'fixture',key:'fixture'}});
  await invoke('navigate',{url:base});await invoke('side',{open:true});
  const original=(await invoke('state')).active;
  const started=await invoke('chat.send',{modelId,text:'complete',mode:'craft'});
  let result;
  await wait(async()=>{
    const state=await invoke('state');
    for(const permission of state.pendingPermissions)await invoke('permission',{id:permission.id,choice:'session'});
    result=await invoke('run.get',{runId:started.runId});return result?.status==='succeeded'||result?.status==='failed';
  });
  assert.equal(result.status,'succeeded');
  const guest=win.contentView.children.find(view=>view.webContents?.getURL().startsWith(base)).webContents;
  assert.equal(await guest.executeJavaScript('document.querySelector("output").textContent'),'kernel success');
  const blocked=await invoke('chat.send',{modelId,text:'blocked',mode:'ask',chatId:await invoke('chat.new')});
  await wait(async()=>(await invoke('run.get',{runId:blocked.runId}))?.status==='failed');
  assert.equal(await guest.executeJavaScript('document.querySelector("output").textContent'),'kernel success');

  const id=await invoke('mcp.save',{value:{name:'Kernel Echo',type:'stdio',command:process.env.DV_AGENT_SMOKE_NODE,args:[path.resolve('tests/mcp-fixture.cjs')],enabled:true}});
  await wait(async()=>(await invoke('state')).mcp.find(m=>m.id===id)?.tools.length);
  assert.equal((await invoke('state')).mcp.find(m=>m.id===id).tools[0].classification,'unknown');
  await invoke('settings',{open:true});
  await wait(()=>evaluate('!document.getElementById("settings-page").hidden'));
  await evaluate('document.querySelector("[data-section=mcp]").click()');
  const selector=`[data-mcp-classify="${id}"][data-tool-name="echo"][data-classification="readonly"]`;
  await wait(()=>evaluate(`!!document.querySelector(${JSON.stringify(selector)})`));
  await evaluate(`(()=>{const button=document.querySelector(${JSON.stringify(selector)});button.closest('details').open=true;button.scrollIntoView();button.click();})()`);
  await wait(async()=>(await invoke('state')).mcp.find(m=>m.id===id)?.tools[0]?.classification==='readonly');
  await fs.writeFile('artifacts/kernel-mcp-classification.png',(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
  await invoke('tab.select',{id:original});
  const echo=await invoke('chat.send',{modelId,text:'echo',mode:'ask',chatId:await invoke('chat.new')});
  await wait(async()=>{
    const state=await invoke('state');
    for(const permission of state.pendingPermissions){
      assert.equal(permission.scope,'mcp-tool:'+JSON.stringify([id,'echo']));
      await invoke('permission',{id:permission.id,choice:'once'});
    }
    return (await invoke('run.get',{runId:echo.runId}))?.status==='succeeded';
  });
  await fs.writeFile('artifacts/kernel-smoke.json',JSON.stringify({passed:true,checks:['Craft plan/execute/structured verification','Ask rejects forged write','MCP unknown default','UI classification persistence','per-tool authorization','readonly MCP execution']},null,2));
  console.log('Kernel desktop smoke passed.');
  clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();
}).catch(error=>{console.error(error);clearTimeout(deadline);server?.closeAllConnections();server?.close();app.exit(1);});
