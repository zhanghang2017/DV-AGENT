const {app,BrowserWindow}=require('electron');
const assert=require('node:assert/strict');
const dns=require('node:dns/promises');
const http=require('node:http');
const {syncBuiltinESMExports}=require('node:module');

if(!process.env.DV_AGENT_DATA_DIR)throw new Error('Use scripts/run-smoke.mjs --research');
app.setPath('userData',process.env.DV_AGENT_DATA_DIR);
app.setPath('sessionData',process.env.DV_AGENT_DATA_DIR);
app.on('window-all-closed',()=>{});
const timeout=setTimeout(()=>app.exit(1),55_000);

app.whenReady().then(async()=>{
  const sites=new Map([['one.example','93.184.215.14'],['two.example','93.184.215.15']]);
  const fixture=http.createServer((req,res)=>{
    if(req.url==='/redirect'){
      res.writeHead(302,{location:'http://outside.example/'});res.end();return;
    }
    res.writeHead(200,{'content-type':'text/html'});
    res.end('<article><h1>Research fixture</h1><p>Verified public source from '+req.headers.host+'.</p></article>');
  });
  await new Promise(resolve=>fixture.listen(0,'127.0.0.1',resolve));
  const originalLookup=dns.lookup,originalRequest=http.request;
  dns.lookup=(host,options)=>sites.has(host)?Promise.resolve([{address:sites.get(host),family:4}]):originalLookup(host,options);
  http.request=(options,callback)=>{
    if(!sites.has(options?.headers?.host))return originalRequest(options,callback);
    assert.equal(options.hostname,sites.get(options.headers.host));
    return originalRequest({...options,hostname:'127.0.0.1',port:fixture.address().port},callback);
  };
  syncBuiltinESMExports();
  const {Tabs}=await import('../dist/desktop/tabs.js');
  const {DesktopHost}=await import('../dist/desktop/host.js');
  const {BrowserMcpHost}=await import('../dist/desktop/browser-mcp-host.js');
  const path=require('node:path');
  const win=new BrowserWindow({show:false});
  await win.webContents.session.setProxy({mode:'direct'});
  const tabs=new Tabs(win,{tabs:{items:[]},save:async()=>{}},()=>{},()=>{});
  const front=tabs.create();
  const mcpHost=new BrowserMcpHost({
    tabs,
    outputDir:path.join(process.env.DV_AGENT_DATA_DIR,'mcp-out'),
    disconnectWhenIdle:true,
  });
  const host=new DesktopHost(tabs,()=>{},()=>{},()=>false);
  host.setBrowserProvider(mcpHost);
  host.register({runId:'research',chatId:'research',tabId:front});
  host.setResearchScope('research',['http://one.example','http://two.example']);
  const workers=['research:worker:one','research:worker:two'];
  const run=(worker,name,args)=>host.execute('browser.run',{runId:worker,name,args});
  try{
    const [first,second]=await Promise.all(workers.map(runId=>host.execute('tab.createIsolated',{runId})));
    const views=[tabs.get(first.tabId).view.webContents,tabs.get(second.tabId).view.webContents];
    assert.notEqual(views[0].session,views[1].session);
    assert.equal(views[0].session.isPersistent(),false);
    assert.equal(views[1].session.isPersistent(),false);
    await assert.rejects(run(workers[0],'browser_snapshot',{tabId:second.tabId}),/自己的后台标签页/);
    await assert.rejects(run(workers[1],'browser_navigate',{url:'http://outside.example/'}),/超出已确认/);
    for(const extra of [{target:'new'},{activate:true},{showInTabBar:true}]){
      await assert.rejects(run(workers[0],'browser_navigate',{url:'http://one.example/',...extra}),/自己的后台标签页/);
      assert.equal(tabs.items.length,3);
      assert.equal(tabs.active,front);
    }
    await assert.rejects(run(workers[0],'browser_navigate',{url:'http://one.example/redirect'}));
    await Promise.all(workers.map((worker,i)=>run(worker,'browser_navigate',{url:i?'http://two.example/':'http://one.example/'})));
    const results=await Promise.all(workers.map(worker=>run(worker,'browser_snapshot',{})));
    assert.deepEqual(results.map(r=>r.result.researchEvidence.origin),['http://one.example','http://two.example']);
    for(const result of results)assert.match(result.result.researchEvidence.excerpt,/Verified public source/);
    assert.equal(tabs.active,front);
    host.cancel('research');
    assert.equal(tabs.items.length,1);
    host.finish('research');
    host.register({runId:'exact',chatId:'exact',tabId:front});
    host.setResearchScope('exact',['http://one.example'],['http://one.example/public']);
    const exactWorker='exact:worker:one';
    await host.execute('tab.createIsolated',{runId:exactWorker});
    await assert.rejects(run(exactWorker,'browser_navigate',{url:'http://one.example/other'}),/超出已确认/);
    await run(exactWorker,'browser_navigate',{url:'http://one.example/public'});
    assert.ok((await run(exactWorker,'browser_snapshot',{})).result.researchEvidence);
    host.finish('exact');
    await mcpHost.dispose().catch(()=>{});

    const local=`http://127.0.0.1:${fixture.address().port}`;
    await tabs.navigate(front,local+'/form');
    const frontPage=tabs.get(front).view.webContents;
    await frontPage.executeJavaScript("document.body.innerHTML='<input id=draft>';document.querySelector('#draft').value='unsaved';document.querySelector('#draft').focus()");
    const ordinaryRef={current:null};
    const ordinary=new DesktopHost(tabs,()=>{
      const h=ordinaryRef.current;
      if(!h)return;
      for(const p of h.pendingPermissions()){
        if(p.scope.startsWith('browser-op:'))h.answer(p.id,'once');
      }
    },()=>{},()=>false,undefined,[],()=>true);
    ordinaryRef.current=ordinary;
    ordinary.register({runId:'open',chatId:'open',tabId:front,allowUserTab:true,requestedOpenUrl:local+'/reference'});
    const opened=await ordinary.execute('browser.run',{runId:'open',name:'browser_tabs',args:{action:'new',url:local+'/reference'}});
    assert.equal(opened.result.action,'new');
    assert.equal(tabs.active,front);
    assert.equal(frontPage.getURL(),local+'/form');
    assert.equal(await frontPage.executeJavaScript('document.activeElement.value'),'unsaved');
    ordinary.finish('open');
    assert.ok(tabs.state().some(tab=>tab.id===opened.result.tabId));
    console.log('Research smoke passed: isolated sessions, source evidence, rejected out-of-scope requests and cancellation');
  }finally{
    host.finish('research');
    win.destroy();
    dns.lookup=originalLookup;http.request=originalRequest;
    syncBuiltinESMExports();
    fixture.closeAllConnections();fixture.close();
  }
}).then(()=>{
  clearTimeout(timeout);
  app.quit();
},error=>{
  console.error(error);
  app.exit(1);
});
