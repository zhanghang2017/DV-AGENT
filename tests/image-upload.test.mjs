import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,writeFile,rm,truncate} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import vm from 'node:vm';
import {EventEmitter} from 'node:events';
import {parseImageSource,identifyImage,downloadImage,prepareImageInPage,MAX_IMAGE_BYTES} from '../dist/desktop/image-upload.js';
import {BrowserTools,browserTools} from '../dist/desktop/browser-tools.js';
import {DesktopHost} from '../dist/desktop/host.js';
import {ChatImages} from '../dist/desktop/chat-images.js';

const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=','base64');
const destination='https://ordinary.test/page';
async function localFixture(run){
  const directory=await mkdtemp(path.join(tmpdir(),'dv-image-prepare-'));
  const file=path.join(directory,'background.png');await writeFile(file,png);
  try{return await run(file,directory);}finally{await rm(directory,{recursive:true,force:true});}
}
function bridge(){
  const window={},scripts=[];
  const context=vm.createContext({window,File,AbortController,Uint8Array,atob});
  const page=new EventEmitter();
  Object.assign(page,{window,scripts,getURL:()=>destination,executeJavaScriptInIsolatedWorld:async()=>({url:destination}),
    executeJavaScript:async code=>{scripts.push(code);return await vm.runInContext(code,context);}});
  return page;
}
const normalize=value=>JSON.parse(JSON.stringify(value));
const defaults=(page,source,extra={})=>({page,source,destination,authorize:async()=>{},checkPage:()=>{},signal:new AbortController().signal,track(){},untrack(){},...extra});
const records=page=>Object.values(page.window.__DV_AGENT_IMAGES__??{});

test('tool sources include attachments and remove the business upload tool',()=>{
  assert.equal(parseImageSource({type:'file',path:path.resolve('image.png')}).type,'file');
  assert.equal(parseImageSource({type:'url',url:'https://images.test/bg.png'}).type,'url');
  assert.equal(parseImageSource({type:'attachment',id:'9507ab4c-394e-4fc9-b06c-a4eda09a9b12'}).type,'attachment');
  for(const value of [null,{type:'file',path:'relative.png'},{type:'attachment',id:'../x'},{type:'attachment',id:'9507ab4c-394e-4fc9-b06c-a4eda09a9b12',chatId:'other'},{type:'url',url:'file:///secret'},{type:'url',url:'https://token@images.test/x'}])assert.throws(()=>parseImageSource(value));
  assert.ok(browserTools.find(tool=>tool.function.name==='browser_prepare_image'));
  assert.ok(!browserTools.find(tool=>tool.function.name==='browser_upload_image'));
});

test('ordinary page receives a File without any SDK and returns metadata only',async()=>localFixture(async file=>{
  const grants=[],page=bridge();
  const result=await prepareImageInPage(defaults(page,{type:'file',path:file},{authorize:async(scope,detail)=>grants.push({scope,detail})}));
  assert.equal(result.ok,true);assert.match(result.data.ref,/^image_[a-f0-9]{32}$/);
  assert.deepEqual(normalize({...result.data,ref:'ref'}),{ref:'ref',filename:'background.png',mimeType:'image/png',size:png.length});
  const record=page.window.__DV_AGENT_IMAGES__[result.data.ref];
  assert.deepEqual(Buffer.from(await record.file.arrayBuffer()),png);assert.equal(record.parts,undefined);
  assert.match(grants[0].scope,/^image-transfer:/);assert.ok(grants[0].detail.includes(destination));
  assert.equal(page.window.__DVSDK__,undefined);assert.equal(JSON.stringify(result).includes('base64'),false);assert.equal(JSON.stringify(result).includes(file),false);
}));

test('denial stops all page writes and source reads',async()=>localFixture(async file=>{
  const page=bridge();
  await assert.rejects(prepareImageInPage(defaults(page,{type:'file',path:file},{authorize:async()=>{throw new Error('用户拒绝此次操作');}})),/拒绝/);
  assert.equal(page.scripts.length,0);
}));

test('URL downloads need no designer credentials and retain no binary result',async()=>{
  const page=bridge();let fetched=0;
  const result=await prepareImageInPage(defaults(page,{type:'url',url:'https://cdn.test/image'},{fetcher:async(url,init)=>{
    fetched++;assert.equal(init.headers,undefined);assert.equal(init.redirect,'manual');return new Response(png,{headers:{'content-type':'image/png'}});
  }}));
  assert.equal(result.ok,true);assert.equal(result.data.filename,'image.png');assert.equal(fetched,1);
  assert.deepEqual(Buffer.from(await records(page)[0].file.arrayBuffer()),png);
});

test('missing, invalid, empty, mismatched and oversized sources never stage a File',async()=>localFixture(async(file,directory)=>{
  const page=bridge();
  for(const [name,data] of [['empty.png',Buffer.alloc(0)],['not.png',Buffer.from('<html>')],['wrong.jpg',png]])await writeFile(path.join(directory,name),data);
  for(const name of ['missing.png','empty.png','not.png','wrong.jpg'])assert.equal((await prepareImageInPage(defaults(page,{type:'file',path:path.join(directory,name)}))).ok,false);
  await truncate(file,MAX_IMAGE_BYTES+1);
  assert.equal((await prepareImageInPage(defaults(page,{type:'file',path:file}))).error.code,'INVALID_IMAGE');assert.equal(records(page).length,0);
}));

test('large images are chunked; a partial transfer failure clears all parts',async()=>localFixture(async file=>{
  const bytes=Buffer.concat([png,Buffer.alloc(800000)]);await writeFile(file,bytes);
  const page=bridge();let cleanup;
  const result=await prepareImageInPage(defaults(page,{type:'file',path:file},{track:(_ref,fn)=>cleanup=fn}));
  assert.equal(result.data.size,bytes.length);assert.equal(records(page)[0].file.size,bytes.length);
  assert.ok(page.scripts.filter(code=>code.includes('t.parts.push')).length>=4);await cleanup();assert.equal(records(page).length,0);
  const broken=bridge(),execute=broken.executeJavaScript;let chunks=0;
  broken.executeJavaScript=code=>{if(code.includes('t.parts.push')&&++chunks===2)throw new Error('transfer failed');return execute(code);};
  assert.equal((await prepareImageInPage(defaults(broken,{type:'file',path:file}))).ok,false);assert.equal(records(broken).length,0);
}));

function toolsFixture(){
  const page=bridge(),tab={id:'t',revision:1,view:{webContents:page}},target={tabId:'t'},controller=new AbortController();
  const tools=new BrowserTools({get:()=>tab,select(){}});
  const call=(name,args={})=>tools.run(name,args,target,async()=>{},controller.signal);
  return {page,tab,tools,call,controller};
}
test('fresh snapshots are mandatory and stale pages cannot receive images',async()=>localFixture(async file=>{
  const {page,tab,call}=toolsFixture(),args={source:{type:'file',path:file}};
  await assert.rejects(call('browser_prepare_image',args),/browser_read/);
  await call('browser_read');const result=await call('browser_prepare_image',args);assert.equal(result.value.ok,true);
  tab.revision++;await assert.rejects(call('browser_prepare_image',args),/browser_read/);
  page.emit('did-start-navigation',{},destination,true,true);await new Promise(resolve=>setImmediate(resolve));assert.equal(records(page).length,0);
}));

test('cancel, tab switch, forget and reset cleanup abort signals and remove references',async()=>localFixture(async file=>{
  for(const action of ['cancel','select','forget','clear']){
    const {page,tools,call,controller}=toolsFixture();await call('browser_read');await call('browser_prepare_image',{source:{type:'file',path:file}});
    const signal=records(page)[0].signal;
    if(action==='cancel')controller.abort();else if(action==='select')await call('browser_select',{tabId:'other'});else if(action==='forget')tools.forget('t');else await tools.clearImages();
    await new Promise(resolve=>setImmediate(resolve));assert.equal(signal.aborted,true,action);assert.equal(records(page).length,0,action);
  }
}));

test('navigation or cancellation during download prevents staging',async()=>{
  for(const abort of [false,true]){
    const page=bridge(),controller=new AbortController();let changed=false;
    const pending=prepareImageInPage(defaults(page,{type:'url',url:'https://cdn.test/a'},{signal:controller.signal,checkPage:()=>{if(changed)throw new Error('页面已变化');},fetcher:async()=>{if(abort)controller.abort();else changed=true;return new Response(png);}}));
    if(abort)await assert.rejects(pending);else assert.equal((await pending).ok,false);
    assert.equal(records(page).length,0);
  }
});

test('Host resolves attachment originals using its own chat ID; no guessed paths',async()=>localFixture(async(_file,dir)=>{
  const images=new ChatImages(path.join(dir,'attachments'),bytes=>({png:bytes,width:1,height:1,modelWidth:1,modelHeight:1}));
  const meta=await images.save('chat',png,'clipboard');
  const {page,tab}=toolsFixture();
  const host=new DesktopHost({get:()=>tab},()=>{},()=>{},()=>false,undefined,undefined,()=>true,undefined,images);
  const call=(name,args={})=>host.execute('browser.run',{runId:'r',name,args});
  host.register({runId:'r',chatId:'chat',tabId:'t'});await call('browser_read');
  const result=(await call('browser_prepare_image',{source:{type:'attachment',id:meta.id}})).result.value;
  assert.equal(result.ok,true);assert.equal(result.data.filename,'clipboard.png');
  assert.deepEqual(Buffer.from(await records(page)[0].file.arrayBuffer()),png);
  host.finish('r');await new Promise(resolve=>setImmediate(resolve));assert.equal(records(page).length,0);
  host.register({runId:'r',chatId:'other-chat',tabId:'t'});await call('browser_read');
  assert.equal((await call('browser_prepare_image',{source:{type:'attachment',id:meta.id}})).result.value.error.code,'ATTACHMENT_NOT_FOUND');host.finish('r');
}));

test('content detection supports existing image formats and rejects HTML pretending to be PNG',()=>{
  for(const [bytes,mime] of [[png,'image/png'],[Buffer.from([255,216,255,1]),'image/jpeg'],[Buffer.from('GIF89a'),'image/gif'],[Buffer.from('RIFF1234WEBP'),'image/webp'],[Buffer.from('<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>'),'image/svg+xml']])assert.equal(identifyImage(bytes).mimeType,mime);
  assert.throws(()=>identifyImage(Buffer.from('<html>login</html>')),/不是支持/);
  assert.equal(identifyImage(Buffer.from('<?xml version="1.0"?>\n<!-- exported -->\n<svg></svg>')).mimeType,'image/svg+xml');
  assert.equal(identifyImage(Buffer.from('<svg/>')).mimeType,'image/svg+xml');
});

test('download follows only authorized HTTP(S) redirects and bounds image size/content',async()=>{
  const grants=[],signal=new AbortController().signal;
  let count=0;
  const image=await downloadImage('https://a.test/bg',signal,async url=>grants.push(url),async()=>{
    count++;return count===1?new Response(null,{status:302,headers:{location:'https://b.test/bg'}}):new Response(png,{headers:{'content-type':'image/png'}});
  });
  assert.deepEqual(image,png);assert.deepEqual(grants,['https://b.test/bg']);
  await assert.rejects(downloadImage('https://a.test',signal,async()=>{throw new Error('denied redirect');},async()=>new Response(null,{status:302,headers:{location:'https://b.test'}})),/denied/);
  for(const response of [new Response('<html>login</html>',{headers:{'content-type':'text/html'}}),new Response(png,{headers:{'content-length':String(MAX_IMAGE_BYTES+1)}}),new Response(png,{headers:{'content-type':'image/jpeg'}}),new Response('missing',{status:404})]){
    await assert.rejects(downloadImage('https://a.test',signal,async()=>{},async()=>response));
  }
});

test('stream size is bounded even when no trustworthy content-length is provided',async()=>{
  let cancelled=false;
  const reader={read:async()=>({done:false,value:{byteLength:MAX_IMAGE_BYTES+1}}),cancel:async()=>{cancelled=true;},releaseLock(){}};
  const response={ok:true,headers:new Headers(),body:{getReader:()=>reader}};
  await assert.rejects(downloadImage('https://cdn.test/a',new AbortController().signal,async()=>{},async()=>response),/128 MiB/);
  assert.equal(cancelled,true);
});



test('Host reset and task cancellation revoke a prepared File already handed to a caller',async()=>localFixture(async file=>{
  for(const action of ['reset','cancel']){
    const {page,tab}=toolsFixture();
    const host=new DesktopHost({get:()=>tab},()=>{},()=>{},()=>false,undefined,undefined,()=>true);
    host.register({runId:'r',chatId:'chat',tabId:'t'});
    const call=(name,args={})=>host.execute('browser.run',{runId:'r',name,args});
    await call('browser_read');await call('browser_prepare_image',{source:{type:'file',path:file}});
    const record=records(page)[0];
    if(action==='reset')host.reset();else host.cancel('r');
    await new Promise(resolve=>setImmediate(resolve));assert.equal(record.signal.aborted,true);assert.equal(records(page).length,0);
  }
}));

test('attachment transfer authorization is required before reading the source',async()=>{
  let reads=0;const page=bridge();
  await assert.rejects(prepareImageInPage(defaults(page,{type:'attachment',id:'9507ab4c-394e-4fc9-b06c-a4eda09a9b12'},{authorize:async()=>{throw new Error('用户拒绝此次操作');},resolveAttachment:async()=>{reads++;return {bytes:png,filename:'image.png',mimeType:'image/png'};}})),/拒绝/);
  assert.equal(reads,0);assert.equal(page.scripts.length,0);
});


test('failed or timed-out browser_eval revokes prepared image signals',async()=>localFixture(async file=>{
  const {page,call}=toolsFixture();await call('browser_read');await call('browser_prepare_image',{source:{type:'file',path:file}});
  const record=records(page)[0],execute=page.executeJavaScript;
  page.executeJavaScript=code=>code.includes('const value=await')?Promise.reject(Object.assign(new Error('tool timed out'),{code:'TOOL_TIMEOUT'})):execute(code);
  await assert.rejects(call('browser_eval',{script:'return await new Promise(()=>{});'}),error=>error.code==='TOOL_TIMEOUT');
  assert.equal(record.signal.aborted,true);assert.equal(records(page).length,0);
}));


test('cleanup tolerates a synchronously destroyed page',async()=>localFixture(async file=>{
  const page=bridge();let cleanup;
  const result=await prepareImageInPage(defaults(page,{type:'file',path:file},{track:(_ref,fn)=>cleanup=fn}));assert.equal(result.ok,true);
  page.executeJavaScript=()=>{throw new Error('Object has been destroyed');};
  await cleanup();
}));
