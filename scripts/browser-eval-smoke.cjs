const {app,BrowserWindow}=require('electron');
const {createServer}=require('node:http');
const assert=require('node:assert/strict');
const path=require('node:path');
const {pathToFileURL}=require('node:url');
if(!process.env.DV_AGENT_DATA_DIR)throw new Error('Use scripts/run-smoke.mjs --eval');
const dataDir=process.env.DV_AGENT_DATA_DIR;
app.setPath('userData',dataDir);
app.setPath('sessionData',dataDir);
app.disableHardwareAcceleration();
app.commandLine.appendSwitch('site-per-process');
const deadline=setTimeout(()=>{console.error('browser eval smoke deadline');app.exit(1);},90000);
let server,window,mcpHost;
const load=async name=>import(pathToFileURL(path.resolve('dist/desktop/'+name+'.js')).href);
function getText(res){
  return (res?.content||[]).filter(c=>c.type==='text').map(c=>c.text).join('\n');
}
function extractRef(snapshotText,pattern){
  for(const line of snapshotText.split(/\r?\n/)){
    if(pattern.test(line)){
      const m=line.match(/\[ref=([^\]]+)\]/);
      if(m)return m[1];
    }
  }
  return null;
}
async function run(){
  await app.whenReady();
  const {BrowserMcpHost}=await load('browser-mcp-host');
  const {DesktopHost}=await load('host');
  const {resolveWebContentsTargetId}=await load('tabs');
  server=createServer((req,res)=>{
    res.setHeader('Content-Type','text/html');
    res.setHeader('Content-Security-Policy',"script-src 'self'; object-src 'none'");
    const port=server.address().port;
    res.end(req.url.startsWith('/child')?'<title>Child</title><button id="child" onclick="window.clicked=(window.clicked||0)+1">Child button</button>':req.url.startsWith('/same')?'<title>Same</title><button id="same">Same button</button>':`<title>Eval fixture</title><button id="main">Main button</button><div id="shadow"></div><iframe title="Child Frame" src="http://localhost:${port}/child"></iframe><iframe id="same-frame" title="Same Frame" src="/same"></iframe>`);
  });
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  window=new BrowserWindow({show:false,webPreferences:{contextIsolation:true,nodeIntegration:false,backgroundThrottling:false}});
  const page=window.webContents;
  let revision=1;
  page.on('did-navigate',()=>revision++);
  const tab={id:'eval',get revision(){return revision;},get url(){return page.getURL();},view:{webContents:page}};
  const tabsProxy={
    items:[tab],
    active:'eval',
    get:()=>tab,
    getCdpTargetId:()=>resolveWebContentsTargetId(page),
  };
  mcpHost=new BrowserMcpHost({
    tabs:tabsProxy,
    outputDir:path.join(dataDir,'mcp-out'),
    disconnectWhenIdle:true,
  });
  const host=new DesktopHost(tabsProxy,()=>{if(host.permission)host.answer(host.permission.id,'session');},()=>{},()=>false);
  host.setBrowserProvider(mcpHost);
  host.register({runId:'eval-smoke',chatId:'eval-smoke',tabId:'eval',profileId:'smoke'});

  const url=`http://127.0.0.1:${server.address().port}/`;
  await page.loadURL(url);

  const call=(name,args)=>host.execute('browser.run',{runId:'eval-smoke',name,args}).then(r=>r.result);

  // 1. Basic sync & async evaluate
  assert.ok(getText(await call('browser_evaluate',{function:'() => document.title'})).includes('Eval fixture'));
  const asyncVal=getText(await call('browser_evaluate',{function:'async () => { await new Promise(r => setTimeout(r, 20)); return { answer: 42 }; }'}));
  assert.ok(asyncVal.includes('42'));

  // 2. Shadow DOM + same-origin & cross-origin iframe refs via official browser_snapshot
  await call('browser_evaluate',{function:'() => { document.getElementById("shadow").attachShadow({mode:"open"}).innerHTML="<button id=inside>Shadow button</button>"; }'});
  const snap=getText(await call('browser_snapshot',{}));
  for(const label of ['Main button','Shadow button','Child button','Same button']){
    const ref=extractRef(snap,new RegExp(label));
    assert.ok(ref,`missing ref for ${label} in snapshot:\n${snap}`);
  }
  const childRef=extractRef(snap,/Child button/);
  await call('browser_click',{target:childRef});
  await call('browser_hover',{target:childRef});

  // 3. Blocked unsafe tool rejected before execution
  await assert.rejects(
    call('browser_run_code_unsafe',{code:'1+1'}),
    e=>e.code==='TOOL_BLOCKED_BY_POLICY'&&e.executionStarted===false,
  );

  // 4. Script error reports failed phase
  await assert.rejects(
    call('browser_evaluate',{function:'() => { throw new TypeError("diagnostic error"); }'}),
    e=>e.phase==='failed',
  );

  host.finish('eval-smoke');
  console.log('browser_evaluate official Playwright MCP Electron smoke passed');
}
run().then(async()=>{clearTimeout(deadline);if(mcpHost)await mcpHost.dispose().catch(()=>{});window?.destroy();server?.close();app.exit(0);},async error=>{console.error(error);clearTimeout(deadline);if(mcpHost)await mcpHost.dispose().catch(()=>{});window?.destroy();server?.close();app.exit(1);});
