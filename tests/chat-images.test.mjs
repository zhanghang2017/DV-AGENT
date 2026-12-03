import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,readFile,readdir,rm,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {ChatImages,MAX_CHAT_IMAGE_BYTES} from '../dist/desktop/chat-images.js';
import {DesktopHost} from '../dist/desktop/host.js';
import {clipboardImages,validateImageBatch} from '../src/ui/chat-images.js';
import {Repository} from '../dist/desktop/repository.js';
import {DesktopApplication} from '../dist/desktop/application.js';
import {createComposer} from '../dist/ui/composer.js';
import {browserTools} from '../dist/desktop/browser-tools.js';

const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aXioAAAAASUVORK5CYII=','base64');
const codec=bytes=>({png:bytes,width:1,height:1,modelWidth:1,modelHeight:1});
async function fixture(t){const dir=await mkdtemp(path.join(tmpdir(),'dv-chat-images-')),closers=[];t.after(async()=>{for(const resource of closers)await resource.close().catch(()=>{});await rm(dir,{recursive:true,force:true,maxRetries:5});});return {dir,closers,images:new ChatImages(path.join(dir,'images'),codec)};}

test('image files survive a new store instance and IDs cannot escape chat scope',async t=>{
  const {dir,images}=await fixture(t),meta=await images.stage('c',png.toString('base64'),'clipboard.png');
  assert.equal(meta.mimeType,'image/png');assert.equal(meta.width,1);assert.equal('data' in meta,false);
  const restarted=new ChatImages(path.join(dir,'images'),codec),image=await restarted.image('c',meta.id);
  assert.equal(image.content[0].data,png.toString('base64'));
  await assert.rejects(restarted.image('other-chat',meta.id));
  await assert.rejects(restarted.image('c','../file'),/无效图片 ID/);
  await images.removeChat('c');await assert.rejects(restarted.image('c',meta.id));
  assert.deepEqual(await readdir(path.join(dir,'images')),[]);
});

test('image sources reject empty, oversized, invalid base64, SVG and decoder failures',async t=>{
  const {dir,images,closers}=await fixture(t);
  for(const data of ['',png.toString('base64')+'?',Buffer.from('text').toString('base64')])await assert.rejects(images.stage('c',data));
  await assert.rejects(images.save('c',Buffer.alloc(MAX_CHAT_IMAGE_BYTES+1)),/20 MiB/);
  await assert.rejects(images.save('c',Buffer.from('<svg xmlns="http://www.w3.org/2000/svg"/>')),/仅支持/);
  const corrupt=new ChatImages(path.join(dir,'bad'),()=>{throw new Error('cannot decode');});
  await assert.rejects(corrupt.save('c',png),/cannot decode/);
});

test('readImage supports attachments on a blank tab and requires authorization for local files',async t=>{
  const names=browserTools.map(tool=>tool.function.name);
  assert.ok(names.includes('readImage'));assert.ok(!names.includes('readimage'));
  const {dir,images}=await fixture(t),meta=await images.save('c',png);
  const file=path.join(dir,'local.png');await writeFile(file,png);
  const pauses=[],host=new DesktopHost({get:()=>({})},()=>{},(_,waiting)=>pauses.push(waiting),()=>false,undefined,undefined,()=>false,undefined,images);
  host.register({runId:'r',chatId:'c',tabId:'blank'});
  const read=source=>host.execute('browser.run',{runId:'r',name:'readImage',args:{source}});
  assert.equal((await read({type:'attachment',id:meta.id})).result.meta.id,meta.id);
  const local=read({type:'file',path:file});
  // realpath completes before the permission request appears.
  for(let i=0;i<50&&!host.permission;i++)await new Promise(resolve=>setTimeout(resolve,10));
  assert.match(host.permission.scope,/^image-read:/);assert.deepEqual(pauses,[true]);
  host.answer(host.permission.id,'once');
  const result=await local;assert.equal(result.result.meta.name,'local.png');assert.deepEqual(pauses,[true,false]);
  assert.equal((await read({type:'attachment',id:result.result.meta.id})).result.meta.id,result.result.meta.id);
  await assert.rejects(read({type:'url',url:'https://example.test/a.png'}),/图片来源/);
  await assert.rejects(read({type:'file',path:'relative.png'}),/绝对路径/);
  const denied=read({type:'file',path:file});
  for(let i=0;i<50&&!host.permission;i++)await new Promise(resolve=>setTimeout(resolve,10));
  host.cancel('r');await assert.rejects(denied);
});

test('clipboard files and batch limits preserve ordinary text-only paste behavior',()=>{
  const image={name:'screenshot.png',type:'image/png',size:10},file={name:'copied.jpg',type:'',size:20};
  assert.deepEqual(clipboardImages({files:[image,file,{name:'notes.txt',type:'text/plain'}]}),[image,file]);
  assert.deepEqual(clipboardImages({files:[]}),[]);
  validateImageBatch([image],4);
  assert.throws(()=>validateImageBatch([image,file],4),/5 张/);
  assert.throws(()=>validateImageBatch([{...image,size:MAX_CHAT_IMAGE_BYTES+1}],0),/20 MiB/);
});

test('image-only messages persist metadata, reject cross-chat attachments and clean files with the chat',async t=>{
  const {dir,images,closers}=await fixture(t);
  const model={id:'m',name:'Vision',model:'vision',baseURL:'https://example.test/v1'};
  await writeFile(path.join(dir,'models.json'),JSON.stringify([{...model,default:true}]));
  await writeFile(path.join(dir,'browser-v2.json'),JSON.stringify({settings:{},conversations:[{id:'c',title:'Chat',messages:[],traces:[],updated:1}]}));
  const credentials={encrypt:async value=>value,decrypt:async value=>value};
  const r=new Repository(dir,credentials);closers.push(r);await r.load();
  let input;
  const backend={status:'ready',state:{},request:async(method,args)=>{if(method==='run.start')input=args;return true;}};
  const service=new DesktopApplication(r,backend,()=>{},()=>{},undefined,undefined,images);
  const meta=await service.request('image.stage',{chatId:'c',data:png.toString('base64'),name:'pasted.png'});
  assert.equal((await service.request('image.preview',{chatId:'c',id:meta.id})).url,'data:image/png;base64,'+png.toString('base64'));
  const other=await service.request('chat.new');
  await assert.rejects(service.request('chat.send',{chatId:other,text:'',attachmentIds:[meta.id],modelId:'m'}));
  await assert.rejects(service.request('chat.send',{chatId:'c',text:'',attachmentIds:Array(6).fill(meta.id),modelId:'m'}),/最多 5/);
  await service.request('chat.send',{chatId:'c',text:'',attachmentIds:[meta.id],modelId:'m'});
  assert.equal(input.chat.messages[0].content,'');assert.deepEqual(input.chat.messages[0].attachments,[meta]);
  assert.ok(!JSON.stringify(await r.chat('c')).includes('base64'));
  await service.interrupted();await r.close();
  const reopened=new Repository(dir,credentials);closers.push(reopened);await reopened.load();
  assert.deepEqual((await reopened.chat('c')).messages[0].attachments,[meta]);
  const offline=new DesktopApplication(reopened,{status:'offline',state:{}},()=>{},()=>{},undefined,undefined,images);
  await offline.request('chat.remove',{id:'c'});await assert.rejects(images.image('c',meta.id));
});

test('an image-only composer sends an empty text body and preserves failed drafts',async()=>{
  let count=1,text='',fail=true,sent=[];
  const composer=createComposer({status:()=>({ready:true,running:false,hasModel:true}),getText:()=>text,setText:value=>{text=value;},hasAttachments:()=>count>0,
    submit:async value=>{sent.push(value);if(fail)throw new Error('failed');count=0;},stop:async()=>{},configure:()=>{},changed:()=>{}});
  assert.equal(composer.phase(),'ready');await assert.rejects(composer.send());assert.equal(count,1);assert.equal(composer.phase(),'ready');
  fail=false;await composer.send();assert.deepEqual(sent,['','']);assert.equal(composer.phase(),'empty');
});


test('original returns source bytes rather than normalized model PNG and maps missing attachments',async t=>{
  const {dir}=await fixture(t);
  const jpeg=Buffer.from([255,216,255,1,2,3]);
  const images=new ChatImages(path.join(dir,'originals'),()=>({png,width:1,height:1,modelWidth:1,modelHeight:1}));
  const meta=await images.save('chat',jpeg,'photo.jpg');
  const original=await images.original('chat',meta.id);
  assert.deepEqual(original.bytes,jpeg);assert.equal(original.mimeType,'image/jpeg');assert.equal(original.filename,'photo.jpg');
  assert.equal((await images.image('chat',meta.id)).content[0].data,png.toString('base64'));
  await assert.rejects(images.original('other-chat',meta.id),error=>error.code==='ATTACHMENT_NOT_FOUND');
  await assert.rejects(images.original('chat','../escape'),/无效图片 ID/);
});
