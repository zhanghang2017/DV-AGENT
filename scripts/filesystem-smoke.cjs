const {app,BrowserWindow,dialog,shell}=require('electron');
const assert=require('node:assert/strict');
const fs=require('node:fs/promises');
const path=require('node:path');
if(!process.env.DV_AGENT_DATA_DIR)throw new Error('Use run-filesystem-smoke.mjs');
const phase=process.argv[2],profile=process.env.DV_AGENT_DATA_DIR;
app.setPath('userData',profile);app.disableHardwareAcceleration();
const deadline=setTimeout(()=>{console.error('Filesystem desktop timeout');app.exit(1);},45000);
let selection=null,opened='';
dialog.showOpenDialog=async()=>selection?{canceled:false,filePaths:[selection]}:{canceled:true,filePaths:[]};
shell.openPath=async directory=>{opened=directory;return '';};
require('../dist/desktop/main.js');
app.whenReady().then(async()=>{
  const wait=async predicate=>{for(let i=0;i<250;i++){if(await predicate())return;await new Promise(r=>setTimeout(r,60));}throw new Error('Filesystem UI timed out');};
  await wait(()=>BrowserWindow.getAllWindows().length);
  const win=BrowserWindow.getAllWindows()[0],evaluate=code=>win.webContents.executeJavaScript(code).catch(error=>{throw new Error(`Renderer check failed: ${code}`,{cause:error});});
  const invoke=(method,args={})=>evaluate(`window.agentBrowser.invoke(${JSON.stringify(method)},${JSON.stringify(args)})`);
  await wait(()=>evaluate('!!window.agentBrowser && !!document.getElementById("mcp-list")').catch(()=>false));
  await wait(async()=>(await invoke('state')).backend.status==='ready');
  await wait(()=>evaluate('!!document.querySelector("[data-filesystem-choose]")'));
  let state=await invoke('state'),server=state.settings.mcp.find(c=>c.id==='builtin-filesystem');
  assert.ok(server);assert.equal(server.command,undefined);
  await invoke('settings',{open:true});await evaluate('document.querySelector("[data-section=mcp]").click()');
  await wait(()=>evaluate('!!document.querySelector("[data-filesystem-choose]")'));
  assert.equal(await evaluate('!!document.querySelector("[data-mcp-remove]")'),false);
  if(phase==='configure'){
    assert.equal(server.enabled,false);assert.equal(await invoke('filesystem.choose'),false);
    assert.equal((await invoke('state')).settings.mcp[0].directory,server.directory);
    selection=path.join(profile,'reports');await fs.mkdir(selection);
    await evaluate('document.querySelector("[data-filesystem-choose]").click()');
    await wait(async()=>(await invoke('state')).settings.mcp[0].directory===selection);
    await invoke('filesystem.open');assert.equal(opened,selection);
    await invoke('mcp.toggle',{id:server.id,enabled:true});
  }else{
    assert.equal(server.enabled,true);assert.equal(server.directory,path.join(profile,'reports'));
  }
  await wait(async()=>(await invoke('state')).mcp.find(c=>c.id===server.id)?.status==='已连接');
  state=await invoke('state');assert.ok(state.mcp.find(c=>c.id===server.id).tools.some(t=>t.name==='write_file'));
  await evaluate('document.querySelector("[data-section=tools]").click()');
  await wait(()=>evaluate('document.querySelectorAll("#tool-list article").length===5'));
  await evaluate('document.getElementById("tools-source").click();document.querySelector("[data-source=mcp]").click()');
  const builtinMcpCount=(state.builtinTools||[]).filter(t=>t.sourceType==='mcp').length;
  const toolCount=state.mcp.find(c=>c.id===server.id).tools.length+builtinMcpCount;
  await wait(()=>evaluate(`document.getElementById("tools-count").textContent.startsWith("${toolCount} / ")`));
  if(phase==='restore'){
    await invoke('mcp.toggle',{id:server.id,enabled:false});
    await wait(async()=>(await invoke('state')).mcp.find(c=>c.id===server.id)?.status==='未连接');
  }
  console.log(`Filesystem desktop ${phase} passed: configuration, directory, tools, restart restoration.`);
  clearTimeout(deadline);win.close();
}).catch(error=>{console.error(error);clearTimeout(deadline);app.exit(1);});
