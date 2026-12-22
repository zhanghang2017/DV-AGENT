const {app,BrowserWindow,nativeImage}=require('electron');
const {createServer}=require('node:http');
const path=require('node:path');
const assert=require('node:assert/strict');

// Standalone real Chromium verification via official @playwright/mcp BrowserMcpHost.
app.disableHardwareAcceleration();
app.commandLine.appendSwitch('force-device-scale-factor','1');
app.on('window-all-closed',()=>{});
if(!process.env.DV_AGENT_DATA_DIR)throw new Error('Run through scripts/run-smoke.mjs --screenshot to isolate test data');
const directory=process.env.DV_AGENT_DATA_DIR;
app.setPath('userData',directory);app.setPath('sessionData',directory);
const deadline=setTimeout(()=>{console.error('Screenshot smoke timed out');app.exit(1);},45000);
(async()=>{
  const server=createServer((req,res)=>{
    res.setHeader('Content-Type','text/html');
    res.end('<style>html,body{margin:0;background:#00ff00}body{height:2400px}footer{position:absolute;top:2300px;height:100px;width:100%;background:#ff0000}</style><footer>bottom</footer>');
  });
  let win;
  let mcpHost;
  try{
    await app.whenReady();console.log('Screenshot smoke: Chromium ready');
    await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
    const {BrowserMcpHost}=await import('../dist/desktop/browser-mcp-host.js');
    const {resolveWebContentsTargetId}=await import('../dist/desktop/tabs.js');
    win=new BrowserWindow({width:800,height:600,show:false,webPreferences:{sandbox:true,backgroundThrottling:false}});
    const page=win.webContents,url=`http://127.0.0.1:${server.address().port}`;
    win.showInactive();
    await page.loadURL(url);
    await page.executeJavaScript('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
    console.log('Screenshot smoke: fixture loaded');
    await page.executeJavaScript('scrollTo(0,400)');
    const before=await page.executeJavaScript('({x:scrollX,y:scrollY,width:innerWidth,height:innerHeight,documentWidth:document.documentElement.scrollWidth})');
    const tab={id:'shot-tab',revision:1,view:{webContents:page}};
    const tabsProxy={
      get:()=>tab,
      getCdpTargetId:()=>resolveWebContentsTargetId(page),
    };
    mcpHost=new BrowserMcpHost({
      tabs:tabsProxy,
      outputDir:path.join(directory,'mcp-out'),
      disconnectWhenIdle:true,
    });
    const target={runId:'shot-smoke',profileId:'smoke',tabId:'shot-tab',pageRevision:1};
    const signal=new AbortController().signal;

    const vpRes=await mcpHost.call(target,'browser_take_screenshot',{fullPage:false,scale:'css'},signal);
    const vpPart=vpRes.content.find(c=>c.type==='image'&&c.data);
    assert.ok(vpPart,'Expected inline image from official browser_take_screenshot (viewport)');
    const vpImg=nativeImage.createFromBuffer(Buffer.from(vpPart.data,'base64'));
    console.log('Screenshot smoke: viewport captured',vpImg.getSize());
    assert.equal(vpImg.getSize().width,before.width);
    assert.equal(vpImg.getSize().height,before.height);

    const fullRes=await mcpHost.call(target,'browser_take_screenshot',{fullPage:true,scale:'css'},signal);
    const fullPart=fullRes.content.find(c=>c.type==='image'&&c.data);
    assert.ok(fullPart,'Expected inline image from official browser_take_screenshot (fullPage)');
    const fullImg=nativeImage.createFromBuffer(Buffer.from(fullPart.data,'base64'));
    assert.equal(fullImg.getSize().width,before.documentWidth);
    assert.equal(fullImg.getSize().height,2400);
    const bottom=fullImg.crop({x:0,y:2390,width:1,height:1}).toBitmap();
    assert.deepEqual([...bottom.subarray(0,4)],[0,0,255,255]);
    console.log('Screenshot smoke passed via official @playwright/mcp: viewport dimensions, full-page bottom pixel verified');
  }finally{
    if(mcpHost)await mcpHost.dispose().catch(()=>{});
    if(win&&!win.isDestroyed())win.destroy();
    server.close();
    clearTimeout(deadline);
  }
})().then(()=>app.quit(),error=>{console.error(error);app.exit(1);});
