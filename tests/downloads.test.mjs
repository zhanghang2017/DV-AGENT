import {createHash} from 'node:crypto';
import assert from 'node:assert/strict';
import {EventEmitter} from 'node:events';
import {mkdtempSync,rmSync,writeFileSync,readFileSync,existsSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {DownloadManager,sanitizeFilename,uniqueDownloadPath} from '../dist/desktop/downloads.js';

class MockDownloadItem extends EventEmitter{
  constructor(filename,url,total=100){
    super();
    this.filename=filename;
    this.url=url;
    this.total=total;
    this.received=0;
    this.savePath='';
    this.cancelled=false;
  }
  getFilename(){return this.filename;}
  getURL(){return this.url;}
  getTotalBytes(){return this.total;}
  getReceivedBytes(){return this.received;}
  setSavePath(value){this.savePath=value;}
  cancel(){this.cancelled=true;this.emit('done',{},'cancelled');}
}

test('sanitizeFilename strips traversal and illegal characters',()=>{
  assert.equal(sanitizeFilename('../../evil:name?.zip'),'evil_name_.zip');
  assert.equal(sanitizeFilename('   ...   '),'download');
});

test('uniqueDownloadPath appends numeric suffix when file exists or is reserved',()=>{
  const dir=mkdtempSync(path.join(tmpdir(),'dv-dl-'));
  try{
    writeFileSync(path.join(dir,'report.pdf'),'1');
    const first=uniqueDownloadPath(dir,'report.pdf');
    assert.equal(path.basename(first),'report (1).pdf');
    const second=uniqueDownloadPath(dir,'report.pdf',new Set([first]));
    assert.equal(path.basename(second),'report (2).pdf');
  }finally{rmSync(dir,{recursive:true,force:true});}
});

test('DownloadManager tracks progress, completion, open, reveal, cancel and clear',async()=>{
  const dir=mkdtempSync(path.join(tmpdir(),'dv-dl-mgr-'));
  const opened=[],revealed=[];let emits=0;
  try{
    const mgr=new DownloadManager(()=>dir,()=>emits++,async f=>{opened.push(f);return '';},f=>revealed.push(f));
    const item=new MockDownloadItem('archive.zip','https://example.com/archive.zip',200);
    const id=mgr.handleItem(item);
    assert.equal(mgr.list().length,1);
    assert.equal(mgr.list()[0].state,'progressing');

    item.received=100;
    item.emit('updated',{},'progressing');
    assert.equal(mgr.list()[0].receivedBytes,100);

    await assert.rejects(()=>mgr.open(id),/尚未下载完成/);

    item.received=200;
    item.emit('done',{},'completed');
    assert.equal(mgr.list()[0].state,'completed');
    await mgr.open(id);
    mgr.reveal(id);
    assert.deepEqual(opened,[path.join(dir,'archive.zip')]);
    assert.deepEqual(revealed,[path.join(dir,'archive.zip')]);

    const item2=new MockDownloadItem('cancel.bin','https://example.com/cancel.bin',50);
    const id2=mgr.handleItem(item2);
    mgr.cancel(id2);
    assert.equal(item2.cancelled,true);
    assert.equal(mgr.list().find(d=>d.id===id2).state,'cancelled');

    mgr.clear();
    assert.equal(mgr.list().length,0);
    assert.ok(emits>=2);
  }finally{rmSync(dir,{recursive:true,force:true});}
});

test('native download setup failure cancels only that item and reports the error',t=>{
  const dir=mkdtempSync(path.join(tmpdir(),'dv-dl-unavailable-'));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const file=path.join(dir,'not-a-directory');
  writeFileSync(file,'keep');
  let directory=()=>{throw new Error('download directory unavailable');};
  const errors=[];
  const manager=new DownloadManager(()=>directory(),()=>{},async()=>'',()=>{},message=>errors.push(message));
  const session=new EventEmitter();
  manager.attach(session);
  const receive=()=>{
    const item=new MockDownloadItem('archive.zip','https://example.com/archive.zip');
    session.emit('will-download',{},item);
    return item;
  };
  assert.equal(receive().cancelled,true);
  directory=()=>file;
  assert.equal(receive().cancelled,true);
  directory=()=>dir;
  const invalid=new MockDownloadItem('archive.zip','https://example.com/archive.zip');
  invalid.setSavePath=()=>{throw new Error('invalid save path');};
  session.emit('will-download',{},invalid);
  assert.equal(invalid.cancelled,true);
  assert.deepEqual(manager.list(),[]);
  assert.deepEqual(errors,Array(3).fill('无法保存下载，请检查系统下载目录'));
  assert.equal(readFileSync(file,'utf8'),'keep');

  const recovered=receive();
  assert.equal(recovered.cancelled,false);
  recovered.emit('done',{},'completed');
  assert.equal(manager.list()[0].state,'completed');
});

const signed='https://assets.example.test/file?signature=private-fixture';
const filename='figma-ABC123-12-34.png';
const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAABklEQVR4nGNgSDnFkIK1AAAAB0lEQVTxHwADwAIs+ittyAAAAABJRU5ErkJggg==','base64');
test('publication callback journals actual collision path and digest before the file appears',async t=>{
  const dir=mkdtempSync(path.join(tmpdir(),'dv-effect-'));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const manager=new DownloadManager(()=>dir,()=>{},async()=>'',()=>{});
  const targets=[];
  const saved=await manager.savePng(signed,filename,new AbortController().signal,async()=>new Response(png),(target,digest)=>{
    assert.equal(existsSync(target),false);
    assert.equal(digest,createHash('sha256').update(png).digest('hex'));
    targets.push(target);
    if(targets.length===1)writeFileSync(target,'keep');
  });
  assert.equal(targets.length,2);
  assert.equal(targets[1],saved.path);
  assert.equal(readFileSync(targets[0],'utf8'),'keep');
  assert.deepEqual(readFileSync(saved.path),png);
  await assert.rejects(manager.savePng(signed,'blocked.png',new AbortController().signal,
    async()=>new Response(png),()=>{throw new Error('journal unavailable');}));
  assert.equal(existsSync(path.join(dir,'blocked.png')),false);
});


test('Figma PNGs are saved without sending credentials, overwriting or publishing the temporary URL',async t=>{
  const dir=mkdtempSync(path.join(tmpdir(),'dv-dl-figma-'));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const found=[];
  const manager=new DownloadManager(()=>dir,()=>{},async file=>{found.push(file);return '';},file=>found.push(file));
  writeFileSync(path.join(dir,filename),'keep');
  const result=await manager.savePng(signed,filename,new AbortController().signal,async(url,options)=>{
    assert.equal(url.href,signed);
    assert.equal(options.headers,undefined);
    assert.equal(options.credentials,'omit');
    assert.equal(options.redirect,'error');
    return new Response(new ReadableStream({
      start(controller){
        for(let offset=0;offset<png.length;offset+=3)controller.enqueue(png.subarray(offset,offset+3));
        controller.close();
      }
    }),{headers:{'content-length':String(png.length)}});
  });
  assert.equal(result.filename,'figma-ABC123-12-34 (1).png');
  assert.deepEqual(readFileSync(result.path),png);
  assert.equal(readFileSync(path.join(dir,filename),'utf8'),'keep');
  const [entry]=manager.list();
  assert.equal(entry.state,'completed');
  assert.equal(entry.receivedBytes,png.length);
  assert.ok(!JSON.stringify({entry,result}).includes('private-fixture'));
  await manager.open(entry.id);manager.reveal(entry.id);
  assert.deepEqual(found,[result.path,result.path]);
});

test('Figma rejects malformed PNG chunks and removes partial files',async t=>{
  const dir=mkdtempSync(path.join(tmpdir(),'dv-dl-figma-'));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const manager=new DownloadManager(()=>dir,()=>{},async()=>'',()=>{});
  const signature=png.subarray(0,8),headerEnd=33,endChunk=png.subarray(-12);
  const badCrc=Buffer.from(png);
  badCrc[headerEnd+8]^=1;
  const invalidLength=Buffer.from(png);
  invalidLength.writeUInt32BE(0x80000000,headerEnd);
  for(const [sample,message] of [
    [Buffer.concat([signature,png.subarray(headerEnd)]),/图片头无效/],
    [Buffer.concat([png.subarray(0,headerEnd),endChunk]),/缺少有效的图像数据/],
    [badCrc,/数据块校验失败/],
    [invalidLength,/数据块无效/],
    [png.subarray(0,png.length-2),/PNG 不完整/],
    [Buffer.concat([png,Buffer.from([0])]),/结束块后仍有数据/]
  ]){
    await assert.rejects(manager.savePng(signed,filename,new AbortController().signal,async()=>new Response(sample)),message);
    assert.equal(manager.list()[0].state,'interrupted');
    assert.equal(existsSync(path.join(dir,filename)),false);
  }
});

test('Figma download cancellation and invalid PNG responses clean partial files',async t=>{
  const dir=mkdtempSync(path.join(tmpdir(),'dv-dl-figma-'));
  t.after(()=>rmSync(dir,{recursive:true,force:true}));
  let entered;
  const streaming=new Promise(resolve=>{entered=resolve;});
  const manager=new DownloadManager(()=>dir,()=>{if(manager.list()[0]?.receivedBytes)entered();},async()=>'',()=>{});
  const pending=manager.savePng(signed,filename,new AbortController().signal,async()=>new Response(new ReadableStream({
    start(controller){controller.enqueue(png.subarray(0,16));},
  })));
  await streaming;
  manager.cancel(manager.list()[0].id);
  await assert.rejects(pending,/已取消/);
  assert.equal(manager.list()[0].state,'cancelled');
  assert.equal(existsSync(path.join(dir,filename)),false);
  await assert.rejects(manager.savePng(signed,filename,new AbortController().signal,async()=>new Response('invalid content')),/不是有效的 PNG/);
  assert.equal(manager.list()[0].state,'interrupted');
  assert.equal(existsSync(path.join(dir,filename)),false);
  await assert.rejects(manager.savePng(signed,filename,new AbortController().signal,async()=>new Response(png.subarray(0,16))),/PNG 不完整/);
  assert.equal(existsSync(path.join(dir,filename)),false);
  await assert.rejects(manager.savePng(signed,'../unsafe.png',new AbortController().signal,async()=>assert.fail('Unexpected fetch')),/无效/);
});
