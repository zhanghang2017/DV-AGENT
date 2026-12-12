import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {mkdir,rm} from 'node:fs/promises';
import {ArtifactsStore} from '../dist/desktop/artifacts.js';
import {DesktopApplication} from '../dist/desktop/application.js';
import {
  CSV_MAX_CELLS,
  CSV_MAX_COLS,
  parseDelimitedTable,
  readBoundedUtf8,
  renderCsvPreviewHTML,
  renderMarkdownPreviewHTML,
} from '../dist/desktop/artifact-preview.js';

const tmpBase=path.join(process.cwd(),'.tmp-artifact-test-'+process.pid);

test('ArtifactsStore.list filters .scratch and helper scripts for deliverablesOnly while preserving pure script tasks',async()=>{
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

    // Pure script task keeps script if no non-script deliverable exists
    await store.write('c2','analyze.py','print("hi")');
    await store.write('c2','.scratch/tmp.py','print("tmp")');
    const c2Deliverables=await store.list('c2',{includeInternal:false});
    assert.deepEqual(c2Deliverables.map(x=>x.name),['analyze.py']);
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

  const mdHtml=renderMarkdownPreviewHTML('notes.md','# 标题\n\n- **重点** [链接](https://example.com)');
  assert.match(mdHtml,/<h1>标题<\/h1>/);
  assert.match(mdHtml,/<strong>重点<\/strong>/);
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
