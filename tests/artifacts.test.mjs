import test from 'node:test';
import assert from 'node:assert/strict';
import os from 'node:os';
import path from 'node:path';
import {mkdir,mkdtemp,readFile,rm,symlink,writeFile} from 'node:fs/promises';
import {ArtifactsStore} from '../dist/desktop/artifacts.js';

test('ArtifactsStore isolates per chat, rejects traversal, and resolves artifact:// URLs',async()=>{
  const dir=await mkdtemp(path.join(os.tmpdir(),'dv-art-'));
  try{
    const store=new ArtifactsStore(dir);
    const meta=await store.write('chat-1','sub/dashboard.html','<h1>Hello</h1>');
    assert.equal(meta.name,'sub/dashboard.html');
    assert.match(meta.previewUrl,/^artifact:\/\/chat\/[a-f0-9]{64}\/sub\/dashboard\.html$/);
    const readBack=await store.read('chat-1','sub/dashboard.html');
    assert.equal(readBack.content,'<h1>Hello</h1>');
    const resolved=await store.resolvePreviewUrl(meta.previewUrl);
    assert.equal(resolved.filePath,meta.path);
    assert.equal(resolved.mimeType,'text/html; charset=utf-8');

    await assert.rejects(()=>store.write('chat-1','../escape.txt','x'),/非法字符|越界/);
    await assert.rejects(()=>store.write('chat-1','C:\\abs.txt','x'),/无效产物文件名/);
    await assert.rejects(()=>store.resolvePreviewUrl('artifact://chat/'+'a'.repeat(64)+'/../secret.txt'),/产物预览路径不完整/);
    await assert.rejects(()=>store.resolvePreviewUrl('artifact://chat/'+'a'.repeat(64)+'/sub/bad%3Aname.txt'),/非法字符|越界/);

    assert.equal((await store.list('chat-2')).length,0);
    await store.removeChat('chat-1');
    assert.equal((await store.list('chat-1')).length,0);
  }finally{
    await rm(dir,{recursive:true,force:true});
  }
});

test('ArtifactsStore blocks Windows junction / symlink escape for read, write, list, and preview',async()=>{
  const dir=await mkdtemp(path.join(os.tmpdir(),'dv-art-junc-'));
  try{
    const outside=path.join(dir,'outside');
    const storeDir=path.join(dir,'store');
    await mkdir(outside,{recursive:true});
    await writeFile(path.join(outside,'secret.txt'),'top-secret','utf8');

    const store=new ArtifactsStore(storeDir);
    const chatDir=store.folder('chat-j');
    await mkdir(chatDir,{recursive:true});
    const linkPath=path.join(chatDir,'escape');
    await symlink(outside,linkPath,process.platform==='win32'?'junction':'dir');

    await assert.rejects(()=>store.read('chat-j','escape/secret.txt'),/符号链接|越界/);
    await assert.rejects(()=>store.write('chat-j','escape/secret.txt','hacked'),/符号链接|越界/);
    await assert.rejects(()=>store.resolveExisting('chat-j','escape/secret.txt'),/符号链接|越界/);
    await assert.rejects(()=>store.resolvePreviewUrl(store.previewUrl('chat-j','escape/secret.txt')),/符号链接|越界/);
    assert.equal((await store.list('chat-j')).length,0);
    assert.equal(await readFile(path.join(outside,'secret.txt'),'utf8'),'top-secret');
  }finally{
    await rm(dir,{recursive:true,force:true});
  }
});

test('deliverablesOnly excludes .scratch and intermediate helper scripts without fallback',async()=>{
  const dir=await mkdtemp(path.join(os.tmpdir(),'dv-art-filter-'));
  try{
    const store=new ArtifactsStore(dir);
    await store.write('c1','.scratch/fetch_list.py','print(1)');
    await store.write('c1','probe.py','print(2)');
    assert.deepEqual(await store.list('c1',{deliverablesOnly:true}),[]);

    await store.write('c1','report.md','# Report');
    const deliverables=await store.list('c1',{deliverablesOnly:true});
    assert.deepEqual(deliverables.map(f=>f.name),['report.md']);
  }finally{
    await rm(dir,{recursive:true,force:true});
  }
});

test('scoped writes preserve identity across revisions and isolate identical names across runs',async t=>{
  const dir=await mkdtemp(path.join(os.tmpdir(),'dv-art-revisions-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const store=new ArtifactsStore(dir);
  const first=await store.write('chat','chart.png','first','utf8','run1');
  const [updated,other]=await Promise.all([
    store.write('chat','chart.png','updated','utf8','run1'),
    store.write('chat','chart.png','other','utf8','run2'),
  ]);
  assert.equal(first.id,updated.id);
  assert.notEqual(first.version,updated.version);
  assert.notEqual(first.digest,updated.digest);
  assert.notEqual(updated.id,other.id);
  assert.equal(await readFile(updated.path,'utf8'),'updated');
  assert.equal(await readFile(other.path,'utf8'),'other');
});

test('ArtifactsStore.write supports append mode atomically for chunked scripts and HTML',async t=>{
  const dir=await mkdtemp(path.join(os.tmpdir(),'dv-art-append-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const store=new ArtifactsStore(dir);
  await store.write('chat','.scratch/build.py','line1\n','utf8','run1',true);
  const appended=await store.write('chat','.scratch/build.py','line2\n','utf8','run1',true);
  assert.equal(await readFile(appended.path,'utf8'),'line1\nline2\n');
});
