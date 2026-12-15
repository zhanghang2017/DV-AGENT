import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,readFile,readdir,rm,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {BrowserTools,browserTools} from '../dist/desktop/browser-tools.js';
import {captureScreenshot} from '../dist/desktop/browser-screenshot.js';
import {DesktopHost} from '../dist/desktop/host.js';

const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=','base64');
async function fixture(t){
  const directory=await mkdtemp(path.join(tmpdir(),'dv-screenshot-'));
  t.after(()=>rm(directory,{recursive:true,force:true}));
  let attached=false;
  const calls=[];
  const page={getURL:()=> 'https://test.local/page',isDestroyed:()=>false,isDevToolsOpened:()=>false,
    executeJavaScriptInIsolatedWorld:async()=> 'visible',
    capturePage:async()=>({getSize:()=>({width:1,height:1}),toPNG:()=>png}),
    debugger:{isAttached:()=>attached,attach:()=>{attached=true;calls.push('attach');},detach:()=>{attached=false;calls.push('detach');},
      sendCommand:async(name,args)=>{calls.push({name,args});return name==='Page.getLayoutMetrics'?{cssContentSize:{x:0,y:0,width:1,height:1}}:{data:png.toString('base64')};}}};
  const tab={id:'bound',revision:0,view:{webContents:page}};
  const tabs={get:id=>{assert.equal(id,'bound');return tab;}};
  const tools=new BrowserTools(tabs,directory);
  const options={page,directory,fullPage:false,url:page.getURL(),signal:new AbortController().signal,checkPage:()=>{}};
  return {directory,page,calls,tab,tabs,tools,options};
}

test('host transports screenshot results and retains the save directory after reset',async t=>{
  const f=await fixture(t);
  const host=new DesktopHost(f.tabs,()=>{},()=>{},()=>false,undefined,undefined,()=>true,f.directory);
  for(const runId of ['first','after-reset']){
    host.register({runId,chatId:'chat',tabId:'bound'});
    const response=await host.execute('browser.run',{runId,name:'browser_screenshot',args:{}});
    assert.equal(response.tabId,'bound');
    assert.deepEqual(await readFile(response.result.path),png);
    host.reset();
  }
});

test('registered tool captures bound tab, authorizes and saves a model-readable PNG',async t=>{
  const f=await fixture(t),grants=[];
  assert.ok(browserTools.some(x=>x.function.name==='browser_screenshot'));
  const result=await f.tools.run('browser_screenshot',{}, {tabId:'bound'},async(...args)=>grants.push(args));
  assert.equal(grants[0][0],'web:https://test.local');
  assert.deepEqual(await readFile(result.path),png);
  assert.deepEqual([result.width,result.height,result.fullPage],[1,1,false]);
  assert.equal(result.content[0].data,png.toString('base64'));
  assert.equal(result.url,f.page.getURL());
  assert.deepEqual(f.calls,[]);
});

test('full page uses document dimensions and releases its debugger',async t=>{
  const f=await fixture(t);
  await f.tools.run('browser_screenshot',{fullPage:true},{tabId:'bound'},async()=>{});
  assert.deepEqual(f.calls[2].args.clip,{x:0,y:0,width:1,height:1,scale:1});
  assert.equal(f.calls[2].args.captureBeyondViewport,true);
  assert.equal(f.calls.at(-1),'detach');
});

test('invalid arguments, denial and navigation never save a screenshot',async t=>{
  const f=await fixture(t);
  for(const args of [{fullPage:'yes'},{path:'other.png'},null])await assert.rejects(f.tools.run('browser_screenshot',args,{tabId:'bound'},async()=>{}),/参数/);
  await assert.rejects(f.tools.run('browser_screenshot',{}, {tabId:'bound'},async()=>{throw new Error('denied');}),/denied/);
  await assert.rejects(f.tools.run('browser_screenshot',{}, {tabId:'bound'},async()=>{f.tab.revision++;}),/页面已变化/);
  assert.deepEqual(await readdir(f.directory),[]);
});

test('busy debugger and open DevTools are preserved',async t=>{
  const f=await fixture(t);
  f.page.debugger.isAttached=()=>true;
  await assert.rejects(captureScreenshot({...f.options,fullPage:true}),/关闭开发者工具/);
  f.page.debugger.isAttached=()=>false;f.page.isDevToolsOpened=()=>true;
  await assert.rejects(captureScreenshot({...f.options,fullPage:true}),/关闭开发者工具/);
  assert.deepEqual(f.calls,[]);
});

test('hidden full-page targets capture via CDP without requiring active visibility',async t=>{
  const f=await fixture(t);f.page.executeJavaScriptInIsolatedWorld=async()=> 'hidden';
  const result=await captureScreenshot({...f.options,fullPage:true});
  assert.equal(result.fullPage,true);
  assert.equal(f.calls.at(-1),'detach');
});

test('deadline (20s) discards a stalled capture without saving files',async t=>{
  const f=await fixture(t);
  t.mock.timers.enable({apis:['setTimeout']});
  f.page.capturePage=()=>new Promise(()=>{});
  f.page.debugger.sendCommand=()=>new Promise(()=>{});
  const pending=captureScreenshot(f.options);
  t.mock.timers.tick(20000);
  await assert.rejects(pending,/超时/);
  assert.deepEqual(await readdir(f.directory),[]);
});

test('capturePage 8s stage timeout falls back to CDP using pageClip and allows open DevTools when capturePage succeeds',async t=>{
  const f=await fixture(t);
  f.page.isDevToolsOpened=()=>true;
  const ok=await captureScreenshot(f.options);
  assert.equal(ok.width,1);
  assert.deepEqual(f.calls,[]);

  f.page.isDevToolsOpened=()=>false;
  f.page.executeJavaScriptInIsolatedWorld=async()=>({viewport:{x:0,y:0,width:100,height:80},page:{x:50,y:420,width:100,height:80}});
  f.page.capturePage=()=>{throw new Error('native failed');};
  await captureScreenshot({...f.options,selector:'#scrolled'});
  const cdpCall=f.calls.find(c=>c&&c.name==='Page.captureScreenshot');
  assert.deepEqual(cdpCall.args.clip,{x:50,y:420,width:100,height:80,scale:1});
  assert.equal(f.calls.at(-1),'detach');

  f.page.isDevToolsOpened=()=>true;
  await assert.rejects(captureScreenshot({...f.options,selector:'#scrolled'}),err=>err.code==='DEVTOOLS_ATTACHED');
});

test('timeout abort still runs afterCapture cleanup independently and discards late native result',async t=>{
  const f=await fixture(t);
  t.mock.timers.enable({apis:['setTimeout']});
  let cleaned=false,release,started;
  const ready=new Promise(r=>started=r);
  f.page.capturePage=()=>{started();return new Promise(resolve=>{release=resolve;});};
  f.page.debugger.sendCommand=()=>new Promise(()=>{});
  const pending=captureScreenshot({...f.options,beforeCapture:async()=>{},afterCapture:async()=>{cleaned=true;}});
  await ready;
  t.mock.timers.tick(20000);
  await assert.rejects(pending,/超时/);
  assert.equal(cleaned,true);
  release?.({getSize:()=>({width:1,height:1}),toPNG:()=>png});
  assert.deepEqual(await readdir(f.directory),[]);
});

test('oversized pages and capture failures release the debugger without files',async t=>{
  const f=await fixture(t);
  f.page.debugger.sendCommand=async()=>({cssContentSize:{width:10000,height:10000}});
  await assert.rejects(captureScreenshot({...f.options,fullPage:true}),/尺寸超限/);
  assert.equal(f.calls.at(-1),'detach');
  f.page.debugger.sendCommand=async()=>{throw new Error('capture failed');};
  await assert.rejects(captureScreenshot({...f.options,fullPage:true}),/capture failed/);
  assert.equal(f.calls.at(-1),'detach');
  assert.deepEqual(await readdir(f.directory),[]);
});

test('cancellation discards late capture results and releases the debugger',async t=>{
  const f=await fixture(t),controller=new AbortController();let release,started;
  const ready=new Promise(resolve=>started=resolve);
  f.page.debugger.sendCommand=()=>{started();return new Promise(resolve=>release=resolve);};
  const pending=captureScreenshot({...f.options,fullPage:true,signal:controller.signal});
  await ready;controller.abort();
  await assert.rejects(pending,/已停止/);
  release({cssContentSize:{width:1,height:1}});
  assert.equal(f.calls.at(-1),'detach');
  assert.deepEqual(await readdir(f.directory),[]);
});

test('changed/closed page, invalid image and failed persistence do not report success',async t=>{
  const f=await fixture(t);
  f.page.capturePage=async()=>{f.options.checkPage=()=>{throw new Error('closed');};return {getSize:()=>({width:1,height:1}),toPNG:()=>png};};
  await assert.rejects(captureScreenshot({...f.options,checkPage:()=>f.options.checkPage()}),/closed/);
  f.options.checkPage=()=>{};
  f.page.capturePage=async()=>({getSize:()=>({width:1,height:1}),toPNG:()=>Buffer.alloc(10)});
  await assert.rejects(captureScreenshot(f.options),/有效 PNG/);
  f.page.capturePage=async()=>({getSize:()=>({width:1,height:1}),toPNG:()=>Buffer.alloc(10*1024*1024+1)});
  await assert.rejects(captureScreenshot(f.options),/10 MiB/);
  f.page.capturePage=async()=>({getSize:()=>({width:1,height:1}),toPNG:()=>png});
  const blocker=path.join(f.directory,'file');await writeFile(blocker,'occupied');
  await assert.rejects(captureScreenshot({...f.options,directory:blocker}));
  assert.deepEqual(await readdir(f.directory),['file']);
});

test('selector captures clipped element bounds and rejects missing or conflicting selectors',async t=>{
  const f=await fixture(t);
  let capturedRect;
  f.page.executeJavaScriptInIsolatedWorld=async()=>({x:10,y:20,width:300,height:200});
  f.page.capturePage=async(rect)=>{capturedRect=rect;return {getSize:()=>({width:300,height:200}),toPNG:()=>png};};
  const result=await f.tools.run('browser_screenshot',{selector:'#chart-1'},{tabId:'bound'},async()=>{});
  assert.deepEqual(capturedRect,{x:10,y:20,width:300,height:200});
  assert.deepEqual([result.width,result.height],[1,1]);

  await assert.rejects(f.tools.run('browser_screenshot',{selector:'#chart-1',fullPage:true},{tabId:'bound'},async()=>{}),/不能同时使用/);
  await assert.rejects(f.tools.run('browser_screenshot',{selector:'   '},{tabId:'bound'},async()=>{}),/无效截图参数/);

  f.page.executeJavaScriptInIsolatedWorld=async()=>null;
  await assert.rejects(f.tools.run('browser_screenshot',{selector:'#missing'},{tabId:'bound'},async()=>{}),/未找到可见的目标元素/);
});

function fakePngWithDims(w,h){
  const buf=Buffer.from(png);
  buf.writeUInt32BE(w,16);
  buf.writeUInt32BE(h,20);
  return buf;
}

test('large screenshots save original PNG on disk while sending downscaled 1280px PNG to model',async t=>{
  const f=await fixture(t);
  const fullBuf=fakePngWithDims(2560,1600);
  const smallBuf=fakePngWithDims(1280,800);
  let resizeOpts;
  f.page.capturePage=async()=>({
    getSize:()=>({width:2560,height:1600}),
    toPNG:()=>fullBuf,
    resize:opts=>{resizeOpts=opts;return {toPNG:()=>smallBuf};}
  });
  const result=await f.tools.run('browser_screenshot',{},{tabId:'bound'},async()=>{});
  assert.equal(resizeOpts.width,1280);
  assert.equal(resizeOpts.height,800);
  assert.deepEqual(await readFile(result.path),fullBuf);
  assert.equal(result.content[0].data,smallBuf.toString('base64'));
  assert.deepEqual([result.width,result.height,result.modelWidth,result.modelHeight,result.scale],[2560,1600,1280,800,0.5]);
});
