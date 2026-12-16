const {app,BrowserWindow,nativeImage}=require('electron');
const {createServer}=require('node:http');
const {readFile}=require('node:fs/promises');
const assert=require('node:assert/strict');

// Standalone real Chromium verification; no app profile or user data is opened.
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
  try{
    await app.whenReady();console.log('Screenshot smoke: Chromium ready');
    await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
    const {captureScreenshot}=await import('../dist/desktop/browser-screenshot.js');
    win=new BrowserWindow({width:800,height:600,show:false,webPreferences:{sandbox:true,backgroundThrottling:false}});
    const page=win.webContents,url=`http://127.0.0.1:${server.address().port}`;
    win.showInactive();
    await page.loadURL(url);
    await page.executeJavaScript('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
    console.log('Screenshot smoke: fixture loaded');
    await page.executeJavaScript('scrollTo(0,400)');
    const before=await page.executeJavaScript('({x:scrollX,y:scrollY,width:innerWidth,height:innerHeight,documentWidth:document.documentElement.scrollWidth})');
    const options={page,directory,fullPage:false,url,signal:new AbortController().signal,checkPage:()=>assert.equal(page.getURL(),url+'/')};
    const viewport=await captureScreenshot(options);
    console.log('Screenshot smoke: viewport captured');
    assert.equal(viewport.width,before.width);assert.equal(viewport.height,before.height);
    const full=await captureScreenshot({...options,fullPage:true});
    assert.equal(full.width,before.documentWidth);assert.equal(full.height,2400);
    const image=nativeImage.createFromBuffer(await readFile(full.path));
    const bottom=image.crop({x:0,y:2390,width:1,height:1}).toBitmap();
    assert.deepEqual([...bottom.subarray(0,4)],[0,0,255,255]);
    assert.deepEqual(await page.executeJavaScript('({x:scrollX,y:scrollY,width:innerWidth,height:innerHeight,documentWidth:document.documentElement.scrollWidth})'),before);
    assert.equal(page.debugger.isAttached(),false);
    console.log('Screenshot smoke passed: viewport dimensions, full-page bottom pixel, unchanged scroll and viewport, debugger cleanup');
  }finally{
    if(win&&!win.isDestroyed())win.destroy();
    server.close();
    clearTimeout(deadline);
  }
})().then(()=>app.quit(),error=>{console.error(error);app.exit(1);});
