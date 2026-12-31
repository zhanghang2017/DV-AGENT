import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {mkdir,mkdtemp,readFile,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {ArtifactsStore} from '../dist/desktop/artifacts.js';
import {DesktopApplication} from '../dist/desktop/application.js';
import {Repository} from '../dist/desktop/repository.js';
import {ArtifactRevisions} from '../dist/desktop/artifact-revisions.js';
import {
  CSV_MAX_CELLS,
  CSV_MAX_COLS,
  CSV_MAX_HTML_BYTES,
  parseDelimitedTable,
  readBoundedUtf8,
  renderCsvPreviewHTML,
  renderMarkdownPreviewHTML,
} from '../dist/desktop/artifact-preview.js';

const tmpBase=path.join(process.cwd(),'.tmp-artifact-test-'+process.pid);

test('artifact revisions apply only the confirmed range and retain the original delivery',async()=>{
  const dir=await mkdtemp(path.join(tmpdir(),'dv-artifact-revision-'));
  const credentials={encrypt:async value=>value,decrypt:async value=>value};
  let repository=new Repository(dir,credentials);
  try{
    await repository.load();
    const chatId='revision-chat',name='notes.md',profileId='profile-a';
    await repository.call('newChat',{id:chatId,title:'Notes',profileId,messages:[],traces:[]});
    const store=new ArtifactsStore(dir);
    const original='# Notes\r\nrepeat repeat\r\n';
    const receipt=await store.write(chatId,name,original);
    let revisions=new ArtifactRevisions(repository,store);
    const request=(action,args={},profile=profileId)=>revisions.request(action,{chatId,name,...args},profile,async(selection,instruction)=>{
      assert.equal(selection,'repeat');assert.equal(instruction,'shorten');
      return 'short';
    });
    await assert.rejects(request('open',{},'other-profile'),/当前身份/);
    const base=await request('open');
    const start=base.text.lastIndexOf('repeat');
    const args={version:base.id,start,end:start+6,instruction:'shorten'};
    const [proposal,stale]=await Promise.all([request('suggest',args),request('suggest',args)]);
    assert.equal((await request('open')).text,base.text);
    const commit={version:base.id,proposalId:proposal.id};
    const [saved,duplicate]=await Promise.all([request('commit',commit),request('commit',commit)]);
    assert.deepEqual(saved,duplicate);
    assert.equal(saved.text,'# Notes\nrepeat short\n');
    assert.equal(saved.versions.length,2);
    assert.equal((await revisions.exportVersion(chatId,name,saved.id,profileId)).toString(),'# Notes\r\nrepeat short\r\n');
    await assert.rejects(revisions.exportVersion(chatId,name,saved.id,'other'));
    await assert.rejects(revisions.exportVersion(chatId,name,'missing',profileId));
    await assert.rejects(request('commit',{version:base.id,proposalId:stale.id}),/已更新/);
    assert.equal(await readFile((await store.resolvePreviewUrl(receipt.previewUrl)).filePath,'utf8'),original);
    assert.equal(await readFile((await store.resolvePreviewUrl(saved.previewUrl)).filePath,'utf8'),'# Notes\r\nrepeat short\r\n');
    await repository.close();
    repository=new Repository(dir,credentials);
    await repository.load();
    revisions=new ArtifactRevisions(repository,store);
    const reopened=await request('open');
    assert.equal(reopened.id,saved.id);
    await store.write(chatId,'notes.txt','a < b');
    const txt=await revisions.request('open',{chatId,name:'notes.txt'},profileId,async()=> '');
    assert.equal(txt.text,'a < b');
    assert.match(txt.previewUrl,/revision\.txt/);
    const restore=await request('restore',{version:saved.id,restoreId:base.id});
    const restored=await request('commit',{version:saved.id,proposalId:restore.id});
    assert.equal(restored.text,base.text);
    assert.equal(restored.versions.length,3);
  }finally{
    await repository.close();
    await rm(dir,{recursive:true,force:true});
  }
});

test('CSV preview counts escaped source and headers against the complete HTML budget',()=>{
  const raw='value\n'+'&'.repeat(1_048_500);
  const html=renderCsvPreviewHTML('limit.csv',raw);
  assert.ok(Buffer.byteLength(html)<=CSV_MAX_HTML_BYTES);
  assert.match(html,/源码预览已截断/);
});

test('file publication is scoped to the run, idempotent and supports binary bytes',async()=>{
  const dir=path.join(tmpBase,'delivery');
  try{
    const store=new ArtifactsStore(dir);
    const chatId='delivery-chat',runId='delivery-run',other='other-run';
    const signal=new AbortController().signal;
    const name='slides/deck.dat',bytes=Buffer.from([0,255,128,1]);
    await store.write(chatId,name,bytes.toString('base64'),'base64',runId);
    await store.write(chatId,'intermediate.csv','a,b','utf8',runId);
    await store.write(chatId,'legacy.md','# History');
    assert.deepEqual((await store.list(chatId)).map(file=>file.name),['legacy.md']);
    assert.deepEqual((await store.list(chatId,{runId})).map(file=>file.name).sort(),['intermediate.csv',name]);
    await assert.rejects(store.submit(chatId,other,name,{},undefined,signal),/文件不存在/);
    await assert.rejects(store.submit(chatId,runId,name,{extension:'.csv'},undefined,signal),/文件后缀/);
    await assert.rejects(store.submit(chatId,runId,'../legacy.md',{},undefined,signal),/非法/);
    await assert.rejects(store.submit(chatId,runId,name,{},undefined,AbortSignal.abort()),/abort/i);
    const [receipt,duplicate]=await Promise.all([
      store.submit(chatId,runId,name,{filename:'deck.dat'},undefined,signal),
      store.submit(chatId,runId,name,{filename:'deck.dat'},undefined,signal),
    ]);
    assert.deepEqual(receipt,duplicate);
    assert.equal(receipt.displayName,'deck.dat');
    assert.deepEqual(await readFile((await store.resolvePreviewUrl(receipt.previewUrl)).filePath),bytes);
    await assert.rejects(store.write(chatId,receipt.name,'tamper'),/内部/);
    await store.write(chatId,name,'conflict','utf8',runId);
    await assert.rejects(store.submit(chatId,runId,name,{},receipt,signal),/不一致/);
    assert.deepEqual(await readFile(receipt.path),bytes);
  }finally{
    await rm(dir,{recursive:true,force:true});
  }
});

test('ArtifactsStore.list filters .scratch and helper scripts for deliverablesOnly without fallback',async()=>{
  const dir=path.join(tmpBase,'store');
  await mkdir(dir,{recursive:true});
  try{
    const store=new ArtifactsStore(dir);
    await store.write('c1','stats-report.html','<h1>Report</h1>');
    await store.write('c1','stats-2026.csv','a,b\n1,2');
    await store.write('c1','fix_csv.py','print(1)');
    await store.write('c1','.scratch/helper.py','print(2)');

    const all=await store.list('c1');
    assert.deepEqual(all.map(x=>x.name).sort(),['.scratch/helper.py','fix_csv.py','stats-2026.csv','stats-report.html']);

    const deliverables=await store.list('c1',{includeInternal:false});
    assert.deepEqual(deliverables.map(x=>x.name).sort(),['stats-2026.csv','stats-report.html']);

    // No non-script deliverable exists: helper/scratch .py scripts are not exposed as deliverables
    await store.write('c2','analyze.py','print("hi")');
    await store.write('c2','.scratch/tmp.py','print("tmp")');
    const c2Deliverables=await store.list('c2',{includeInternal:false});
    assert.deepEqual(c2Deliverables.map(x=>x.name),[]);
  }finally{
    await rm(tmpBase,{recursive:true,force:true});
  }
});

test('DesktopApplication handles artifact.open and artifact.reveal locally without forwarding to backend',async()=>{
  const dir=path.join(tmpBase,'app');
  await mkdir(dir,{recursive:true});
  try{
    const store=new ArtifactsStore(dir);
    const meta=await store.write('chat-a','report.csv','col1,col2\n1,2');
    const opened=[];
    const revealed=[];
    let backendCalled=false;
    const repo={
      publicSettings:()=>({selectedModel:'m1',models:[],skills:[],mcp:[]}),
      call:async()=>{},
      editConfig:async()=>{},
    };
    const backend={
      state:{running:false},
      request:async(method)=>{backendCalled=true;throw new Error(`unexpected backend call: ${method}`);},
    };
    const app=new DesktopApplication(
      repo,
      backend,
      ()=>{},
      ()=>{},
      ()=>{},
      '',
      undefined,
      undefined,
      ()=>{},
      store,
      async file=>{opened.push(file);},
      file=>{revealed.push(file);}
    );
    assert.equal(await app.request('artifact.open',{chatId:'chat-a',name:'report.csv'}),true);
    assert.equal(await app.request('artifact.reveal',{chatId:'chat-a',name:'report.csv'}),true);
    assert.equal(backendCalled,false);
    assert.equal(opened.length,1);
    assert.equal(revealed.length,1);
    assert.equal(opened[0],meta.path);
    assert.equal(revealed[0],meta.path);
  }finally{
    await rm(tmpBase,{recursive:true,force:true});
  }
});

test('renderCsvPreviewHTML and renderMarkdownPreviewHTML render safe HTML tables and documents',()=>{
  const rows=parseDelimitedTable('\uFEFF"指标,名称",数值\r\nGDP,"107,1071"\r\n');
  assert.deepEqual(rows,[['指标,名称','数值'],['GDP','107,1071']]);

  const csvHtml=renderCsvPreviewHTML('stats-2026.csv','指标,数值\nGDP,<script>alert(1)</script>');
  assert.match(csvHtml,/<table>/);
  assert.match(csvHtml,/<th>指标<\/th>/);
  assert.doesNotMatch(csvHtml,/<script>alert\(1\)<\/script>/);
  assert.match(csvHtml,/&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.match(csvHtml,/id="m-split"/);
  assert.match(csvHtml,/<pre class="raw-pane">/);

  const mdHtml=renderMarkdownPreviewHTML('notes.md','# 标题\n\n- **重点** [链接](https://example.com)');
  assert.match(mdHtml,/<h1>标题<\/h1>/);
  assert.match(mdHtml,/<strong>重点<\/strong>/);
  assert.match(mdHtml,/id="v-split"/);
  assert.match(mdHtml,/script-src 'none'/);
  assert.match(mdHtml,/<pre class="raw-pane"># 标题/);
});

test('renderCsvPreviewHTML enforces 64-col, 20000-cell, HTML byte limits and preserves quoted multiline cells', async () => {
  const multi = parseDelimitedTable('col1,col2\n"line1\nline2",ok\n');
  assert.deepEqual(multi, [['col1', 'col2'], ['line1\nline2', 'ok']]);

  // Wide table > 64 cols is capped at 64 cols with truncation notice
  const wideHeader = Array.from({ length: 80 }, (_, i) => `c${i}`).join(',');
  const wideRow = Array.from({ length: 80 }, (_, i) => `v${i}`).join(',');
  const wideHtml = renderCsvPreviewHTML('wide.csv', `${wideHeader}\n${wideRow}`);
  assert.match(wideHtml, new RegExp(`超过 ${CSV_MAX_COLS} 列`));
  assert.doesNotMatch(wideHtml, /<th>c64<\/th>/);

  // Cell cap (20,000 cells) stops cleanly at complete rows
  const cols10 = Array.from({ length: 10 }, (_, i) => `h${i}`).join(',');
  const row10 = Array.from({ length: 10 }, () => 'val').join(',');
  const manyRows = [cols10, ...Array.from({ length: 2500 }, () => row10)].join('\n');
  const cellCappedHtml = renderCsvPreviewHTML('cells.csv', manyRows);
  assert.match(cellCappedHtml, new RegExp(`超过 ${CSV_MAX_CELLS} 单元格`));

  // readBoundedUtf8 caps at maxBytes
  const dir = path.join(tmpBase, 'bounded');
  await mkdir(dir, { recursive: true });
  try {
    const file = path.join(dir, 'big.csv');
    const { writeFile } = await import('node:fs/promises');
    await writeFile(file, 'a,b\n' + 'x,y\n'.repeat(500), 'utf8');
    const res = await readBoundedUtf8(file, 64);
    assert.equal(res.truncated, true);
    assert.ok(Buffer.byteLength(res.text, 'utf8') <= 64);
  } finally {
    await rm(tmpBase, { recursive: true, force: true });
  }
});

test('ArtifactsStore.edit performs atomic multi-span replacements and DesktopHost artifact.list hides .scratch by default', async () => {
  const dir = path.join(tmpBase, 'edit-and-list');
  await mkdir(dir, { recursive: true });
  try {
    const store = new ArtifactsStore(dir);
    await store.write('chat-1', 'report.md', '# Title\nAlpha: 1\nBeta: 2\n');
    await store.write('chat-1', '.scratch/patch.py', 'print("helper")');

    const edited = await store.edit('chat-1', 'report.md', [
      { target: 'Alpha: 1', replacement: 'Alpha: 10' },
      { target: 'Beta: 2', replacement: 'Beta: 20' },
    ]);
    assert.equal(edited.replacements, 2);
    assert.equal(edited.previews.length, 2);
    assert.ok(edited.previews[0].includes('Alpha: 10'));
    const readBack = await store.read('chat-1', 'report.md');
    assert.equal(readBack.content, '# Title\nAlpha: 10\nBeta: 20\n');

    await assert.rejects(store.edit('chat-1', 'report.md', [{ target: 'Alpha: 10', replacement: 'Alpha: 10' }]), /第 1 项 edit.*相同/);
    await assert.rejects(store.edit('chat-1', 'report.md', [{ target: 'Missing', replacement: 'x' }]), /第 1 项 edit 未在产物中找到/);
    await assert.rejects(store.edit('chat-1', 'report.md', [
      { target: 'Alpha: 10', replacement: 'A' },
      { target: 'Beta: 999', replacement: 'B' },
    ]), /第 2 项 edit 未在产物中找到.*最接近第 3 行：Beta: 20/);
    await assert.rejects(store.edit('chat-1', 'report.md', [
      { target: 'Alpha: 10', replacement: 'A' },
      { target: '10', replacement: 'B' },
    ]), /重叠/);

    const { DesktopHost } = await import('../dist/desktop/host.js');
    const host = new DesktopHost({ get: () => null }, () => {}, () => {}, () => false, undefined, undefined, undefined, undefined, undefined, store);
    host.register({ runId: 'r-list', chatId: 'chat-1', tabId: 't1' });
    const listed = await host.execute('artifact.list', { runId: 'r-list' });
    assert.deepEqual(listed.map(x => x.name), ['report.md']);
    const listedWithInternal = await host.execute('artifact.list', { runId: 'r-list', includeInternal: true });
    assert.deepEqual(listedWithInternal.map(x => x.name).sort(), ['.scratch/patch.py', 'report.md']);

    await assert.rejects(host.execute('workspace.exec',{runId:'r-list',command:'Write-Output legacy'}),{code:'WORKSPACE_CONTRACT_CHANGED'});
  } finally {
    await rm(tmpBase, { recursive: true, force: true });
  }
});

test('ArtifactsStore deliverablesOnly never leaks .scratch scripts when no deliverables exist', async () => {
  const tmpBase = await mkdtemp(path.join(tmpdir(), 'dv-scratch-only-'));
  try {
    const store = new ArtifactsStore(path.join(tmpBase, 'artifacts'));
    await store.write('chat-s', '.scratch/probe.py', 'print(1)');
    const deliverables = await store.list('chat-s', { deliverablesOnly: true });
    assert.deepEqual(deliverables, []);
  } finally {
    await rm(tmpBase, { recursive: true, force: true });
  }
});

test('ArtifactsStore V2 conditional write enforces exclusive create, version checks, and draft/session scope isolation', async () => {
  const dir = await mkdtemp(path.join(tmpdir(), 'dv-v2-cond-'));
  try {
    const store = new ArtifactsStore(path.join(dir, 'artifacts'));
    // W06: Exclusive create succeeds once and rejects duplicate without overwriting original
    const created = await store.write('chat-v2', 'notes.md', 'original text', 'utf8', undefined, { createOnly: true });
    assert.equal(created.verified, true);
    assert.equal(created.storageScope, 'session');
    assert.ok(created.version?.startsWith('session:'));
    await assert.rejects(
      store.write('chat-v2', 'notes.md', 'overwrite attempt', 'utf8', undefined, { createOnly: true }),
      (err) => err?.code === 'ALREADY_EXISTS'
    );
    const afterDup = await store.read('chat-v2', 'notes.md');
    assert.equal(afterDup.content, 'original text');

    // W07: Versioned edit succeeds with matching version and rejects stale version
    const edited = await store.edit('chat-v2', 'notes.md', [{ target: 'original', replacement: 'updated' }], undefined, {
      expectedVersion: afterDup.version,
      expectedDigest: afterDup.digest,
      expectedStorageScope: 'session',
    });
    assert.equal(edited.verified, true);
    assert.notEqual(edited.version, afterDup.version);
    await assert.rejects(
      store.edit('chat-v2', 'notes.md', [{ target: 'updated', replacement: 'stale' }], undefined, {
        expectedVersion: afterDup.version,
        expectedDigest: afterDup.digest,
        expectedStorageScope: 'session',
      }),
      (err) => err?.code === 'VERSION_CONFLICT'
    );
    assert.equal((await store.read('chat-v2', 'notes.md')).content, 'updated text');

    // W08: Session version cannot be used to edit a run draft
    await store.write('chat-v2', 'notes.md', 'draft body', 'utf8', 'run-v2', { createOnly: true });
    await assert.rejects(
      store.edit('chat-v2', 'notes.md', [{ target: 'draft', replacement: 'wrong' }], 'run-v2', {
        expectedVersion: edited.version,
        expectedStorageScope: 'draft',
      }),
      (err) => err?.code === 'TARGET_SCOPE_MISMATCH'
    );
    assert.equal((await store.read('chat-v2', store.draftName('run-v2', 'notes.md'), { runId: 'run-v2', storageScope: 'draft' })).content, 'draft body');
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('W17-W19: ArtifactsStore per-target mutex prevents concurrent version overwrites without global blocking', async () => {
  const dir = await mkdtemp(path.join(tmpdir(), 'dv-v2-mutex-'));
  try {
    const store = new ArtifactsStore(path.join(dir, 'artifacts'));
    const origWriteUnlocked = store.writeUnlocked.bind(store);

    // W17: Two concurrent edits with the same expectedVersion -> exactly one succeeds, other gets VERSION_CONFLICT.
    await store.write('chat-m', 'doc.md', 'alpha beta');
    const v1 = await store.read('chat-m', 'doc.md');
    let resolveFirstEntered;
    const firstEntered = new Promise(r => { resolveFirstEntered = r; });
    let releaseFirst;
    const firstGate = new Promise(r => { releaseFirst = r; });
    let pausedOnce = false;
    store.writeUnlocked = async (...args) => {
      if (!pausedOnce && args[1] === 'doc.md') {
        pausedOnce = true;
        resolveFirstEntered();
        await firstGate;
      }
      return origWriteUnlocked(...args);
    };
    const edit1 = store.edit('chat-m', 'doc.md', [{ target: 'alpha', replacement: 'ALPHA' }], undefined, {
      expectedVersion: v1.version,
      expectedDigest: v1.digest,
      expectedStorageScope: 'session',
    });
    await firstEntered;
    const edit2 = store.edit('chat-m', 'doc.md', [{ target: 'beta', replacement: 'BETA' }], undefined, {
      expectedVersion: v1.version,
      expectedDigest: v1.digest,
      expectedStorageScope: 'session',
    });
    releaseFirst();
    const [r1, r2] = await Promise.allSettled([edit1, edit2]);
    assert.equal(r1.status, 'fulfilled');
    assert.equal(r2.status, 'rejected');
    assert.equal(r2.reason?.code, 'VERSION_CONFLICT');
    assert.equal((await store.read('chat-m', 'doc.md')).content, 'ALPHA beta');
    assert.equal(store.targetLocks.size, 0);

    // Also verify unhooked real concurrency (including Windows case-equivalent alias if on win32).
    store.writeUnlocked = origWriteUnlocked;
    const v2 = await store.read('chat-m', 'doc.md');
    const aliasName = process.platform === 'win32' ? 'DOC.md' : 'doc.md';
    const settledRaw = await Promise.allSettled([
      store.edit('chat-m', 'doc.md', [{ target: 'ALPHA', replacement: 'A1' }], undefined, { expectedVersion: v2.version }),
      store.edit('chat-m', aliasName, [{ target: 'beta', replacement: 'B1' }], undefined, { expectedVersion: v2.version }),
    ]);
    assert.equal(settledRaw.filter(x => x.status === 'fulfilled').length, 1);
    const rejectedRaw = settledRaw.filter(x => x.status === 'rejected');
    assert.equal(rejectedRaw.length, 1);
    assert.equal(rejectedRaw[0].reason?.code, 'VERSION_CONFLICT');
    assert.equal(store.targetLocks.size, 0);

    // W18: Normal write racing with conditional edit -> serialized; stale edit cannot overwrite new write.
    await store.write('chat-m', 'race.md', 'v1 content');
    const raceV1 = await store.read('chat-m', 'race.md');
    let resolveWriteEntered;
    const writeEntered = new Promise(r => { resolveWriteEntered = r; });
    let releaseWrite;
    const writeGate = new Promise(r => { releaseWrite = r; });
    let pausedWrite = false;
    store.writeUnlocked = async (...args) => {
      if (!pausedWrite && args[1] === 'race.md') {
        pausedWrite = true;
        resolveWriteEntered();
        await writeGate;
      }
      return origWriteUnlocked(...args);
    };
    const wPromise = store.write('chat-m', 'race.md', 'v2 from write');
    await writeEntered;
    const staleEditPromise = store.edit('chat-m', 'race.md', [{ target: 'v1', replacement: 'stale' }], undefined, {
      expectedVersion: raceV1.version,
      expectedDigest: raceV1.digest,
    });
    releaseWrite();
    const [wRes, eRes] = await Promise.allSettled([wPromise, staleEditPromise]);
    assert.equal(wRes.status, 'fulfilled');
    assert.equal(eRes.status, 'rejected');
    assert.equal(eRes.reason?.code, 'VERSION_CONFLICT');
    assert.equal((await store.read('chat-m', 'race.md')).content, 'v2 from write');
    assert.equal(store.targetLocks.size, 0);

    // W19: Concurrent operations on different target files do not block each other.
    store.writeUnlocked = origWriteUnlocked;
    await store.write('chat-m', 'file-a.md', 'A1');
    await store.write('chat-m', 'file-b.md', 'B1');
    let resolveAEntered;
    const aEntered = new Promise(r => { resolveAEntered = r; });
    let releaseA;
    const aGate = new Promise(r => { releaseA = r; });
    store.writeUnlocked = async (...args) => {
      if (args[1] === 'file-a.md') {
        resolveAEntered();
        await aGate;
      }
      return origWriteUnlocked(...args);
    };
    let aFinished = false;
    const aPromise = store.write('chat-m', 'file-a.md', 'A2').then(res => { aFinished = true; return res; });
    await aEntered;
    await store.write('chat-m', 'file-b.md', 'B2');
    await store.edit('chat-m', 'file-b.md', [{ target: 'B2', replacement: 'B3' }]);
    assert.equal(aFinished, false, 'file-b operations must complete without waiting on file-a lock');
    releaseA();
    await aPromise;
    assert.equal((await store.read('chat-m', 'file-a.md')).content, 'A2');
    assert.equal((await store.read('chat-m', 'file-b.md')).content, 'B3');
    assert.equal(store.targetLocks.size, 0);
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
