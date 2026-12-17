const {app,BrowserWindow}=require('electron');
const {createServer}=require('node:http');
const assert=require('node:assert/strict');

if(!process.env.DV_AGENT_DATA_DIR)throw new Error('Run through run-smoke.mjs --handoff');
app.setPath('userData',process.env.DV_AGENT_DATA_DIR);
app.disableHardwareAcceleration();

const fixture={
  account:'phase4a-fixture-account',
  password:'phase4a-fixture-password',
  code:'phase4a-fixture-code',
  bio:'Local profile bio after login',
};
const leaks=[];
const wait=async(fn,label)=>{
  for(let attempt=0;attempt<300;attempt++){
    const value=await fn();
    if(value)return value;
    await new Promise(resolve=>setTimeout(resolve,50));
  }
  throw new Error('Timed out waiting for '+label);
};
const send=(res,delta)=>{
  res.writeHead(200,{'Content-Type':'text/event-stream'});
  res.end('data: '+JSON.stringify({choices:[{delta}]})+'\n\ndata: [DONE]\n\n');
};
const server=createServer(async(req,res)=>{
  const url=new URL(req.url,base);
  if(url.pathname==='/v1/chat/completions'){
    let raw='';
    for await(const chunk of req)raw+=chunk;
    for(const [kind,secret] of Object.entries(fixture)){
      if(kind!=='bio'&&raw.includes(secret))leaks.push(kind);
    }
    const {messages}=JSON.parse(raw);
    const results=messages.filter(message=>message.role==='tool');
    const find=id=>results.find(result=>result.tool_call_id===id);
    const call=(id,name,args={})=>send(res,{tool_calls:[{index:0,id,function:{name,arguments:JSON.stringify(args)}}]});
    if(!find('navigate'))return call('navigate','browser_navigate',{url:base+'/profile'});
    if(!find('tabs'))return call('tabs','browser_tabs');
    if(!find('first-handoff'))return call('first-handoff','browser_handoff',{reason:'Sign in to the fixture'});
    if(!find('retry'))return call('retry','browser_handoff',{reason:'Finish signing in to the local fixture'});
    if(!find('read'))return call('read','browser_read');
    if(!find('read').content.includes(fixture.bio))return send(res,{content:'The profile cannot be verified.'});
    if(!find('resolve'))return call('resolve','browser_task_resolve',{summary:fixture.bio,references:['read']});
    return send(res,{content:fixture.bio});
  }
  if(req.method==='POST'&&url.pathname==='/login'){
    let submitted='';
    for await(const chunk of req)submitted+=chunk;
    const values=new URLSearchParams(submitted);
    if(values.get('username')!==fixture.account||values.get('password')!==fixture.password){
      res.writeHead(401);return res.end();
    }
    res.writeHead(303,{Location:'/profile','Set-Cookie':'signed_in=1; HttpOnly; SameSite=Lax'});
    return res.end();
  }
  if(url.pathname==='/profile'&&!req.headers.cookie?.includes('signed_in=1')){
    res.writeHead(302,{Location:'/login?code='+fixture.code});
    return res.end();
  }
  res.setHeader('Content-Type','text/html');
  if(url.pathname==='/login'){
    return res.end('<title>Fixture login</title><form method="post" action="/login"><input name="username" autocomplete="username"><input name="password" type="password" autocomplete="current-password"><button type="submit">Sign in</button></form>');
  }
  res.end('<title>Fixture profile</title><main>'+ (url.pathname==='/profile'?fixture.bio:'Local fixture') +'</main>');
});
let base;
server.listen(0,'127.0.0.1',()=>{
  base='http://127.0.0.1:'+server.address().port;
  require('../dist/desktop/main.js');
});
const deadline=setTimeout(()=>{console.error('Handoff smoke timed out');app.exit(1);},45000);

app.whenReady().then(async()=>{
  const win=await wait(()=>BrowserWindow.getAllWindows()[0],'main window');
  const evaluate=code=>win.webContents.executeJavaScript(code);
  await wait(()=>evaluate('!!window.agentBrowser').catch(()=>false),'desktop bridge');
  const invoke=(method,args={})=>evaluate(`window.agentBrowser.invoke(${JSON.stringify(method)},${JSON.stringify(args)})`);
  await wait(async()=>(await invoke('state')).backend.status==='ready','backend');
  const modelId=await invoke('model.save',{value:{name:'Handoff fixture',baseURL:base+'/v1',model:'fixture',key:'fixture'}});
  await invoke('navigate',{url:base});
  await invoke('side',{open:true});
  const {runId}=await invoke('chat.send',{modelId,text:'Open the protected profile and read the account bio.',mode:'craft'});
  const currentRun=()=>invoke('run.get',{runId});
  const waitForHandoff=previousId=>wait(async()=>{
    const state=await invoke('state');
    for(const permission of state.pendingPermissions)await invoke('permission',{id:permission.id,choice:'session'});
    const run=await currentRun();
    if(['succeeded','failed','cancelled'].includes(run?.status))throw new Error('Run ended before handoff: '+JSON.stringify(run));
    return run?.pendingInteraction?.kind==='handoff'&&run.pendingInteraction.id!==previousId&&run.pendingInteraction;
  },'handoff');
  const returnControl=async interaction=>{
    await wait(()=>evaluate(`!!document.querySelector('[data-handoff-resume="${interaction.id}"]')`),'handoff card');
    await evaluate(`document.querySelector('[data-handoff-resume="${interaction.id}"]').click()`);
  };
  const first=await waitForHandoff();
  assert.equal(first.url,base+'/login');
  const guest=win.contentView.children.find(view=>view.webContents?.getURL().startsWith(base+'/login'))?.webContents;
  assert.ok(guest);
  const firstState=await invoke('state');
  assert.notEqual(firstState.active,first.tabId);
  await returnControl(first);
  const second=await waitForHandoff(first.id);
  assert.equal(second.tabId,first.tabId);
  await evaluate(`document.querySelector('[data-agent-view-tab="${second.tabId}"]').click()`);
  await guest.executeJavaScript(`document.querySelector('[name=username]').value=${JSON.stringify(fixture.account)};document.querySelector('[name=password]').value=${JSON.stringify(fixture.password)};document.querySelector('form').requestSubmit();void 0`);
  await wait(()=>guest.getURL()===base+'/profile','login redirect');
  await returnControl(second);
  const run=await wait(async()=>{
    const snapshot=await currentRun();
    return ['succeeded','failed','cancelled'].includes(snapshot?.status)&&snapshot;
  },'verified profile result');
  assert.equal(run.status,'succeeded',JSON.stringify(run));
  assert.equal(run.browserResolution.summary,fixture.bio);
  assert.deepEqual(run.browserResolution.references,['read']);
  const saved=JSON.stringify({run,chat:await invoke('chat.get',{id:run.chatId})});
  for(const [kind,secret] of Object.entries(fixture)){
    if(kind!=='bio')assert.equal(saved.includes(secret),false,kind+' appeared in saved execution state');
  }
  assert.deepEqual(leaks,[]);
  console.log('Handoff smoke passed.');
  finish(0);
}).catch(error=>{console.error(error);finish(1);});

function finish(code){
  server.closeAllConnections();
  server.close();
  if(code){
    clearTimeout(deadline);
    app.exit(code);
  }else{
    app.once('will-quit',()=>clearTimeout(deadline));
    app.quit();
  }
}
