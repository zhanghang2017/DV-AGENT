// Run with: node_modules/.bin/electron scripts/artifact-preview-smoke.cjs [report.md]
const {app,BrowserWindow,protocol,session}=require('electron');
const {mkdtemp,readFile,mkdir,writeFile,rm}=require('node:fs/promises');
const os=require('node:os');
const path=require('node:path');
const assert=require('node:assert/strict');
const {ArtifactsStore}=require('../dist/desktop/artifacts.js');
const {readBoundedUtf8,renderMarkdownPreviewHTML}=require('../dist/desktop/artifact-preview.js');

protocol.registerSchemesAsPrivileged([{scheme:'artifact',privileges:{standard:true,secure:true,supportFetchAPI:true}}]);
app.disableHardwareAcceleration();
let profile,win;
const deadline=setTimeout(()=>{console.error('Markdown preview smoke timed out');app.exit(1);},30000);
app.whenReady().then(async()=>{
  profile=await mkdtemp(path.join(os.tmpdir(),'dv-markdown-preview-'));
  const store=new ArtifactsStore(profile);
  const previewSession=session.fromPartition('markdown-preview-smoke');
  previewSession.protocol.handle('artifact',async request=>{
    const {filePath}=await store.resolvePreviewUrl(request.url);
    const {text,truncated}=await readBoundedUtf8(filePath);
    return new Response(renderMarkdownPreviewHTML(path.basename(filePath),text,truncated),{
      headers:{'content-type':'text/html; charset=utf-8'},
    });
  });
  win=new BrowserWindow({show:false,width:1040,height:900,webPreferences:{partition:'markdown-preview-smoke',nodeIntegration:false,contextIsolation:true,sandbox:true}});
  const evaluate=code=>win.webContents.executeJavaScript(code);
  const report=process.argv[2]?await readFile(path.resolve(process.argv[2]),'utf8'):
    '# 报告\n\n| 维度 | 读数 | 期间 | 说明 |\n|---|---:|:---:|---|\n| GDP | **4.5%** | 2026Q3 | 增长 |\n\n---\n\n1. 证据\n2. 结论';
  const meta=await store.write('preview','报告.md',report);
  await win.loadURL(meta.previewUrl+'?preview=1');
  const counts=await evaluate(`({tables:document.querySelectorAll('table').length,rules:document.querySelectorAll('hr').length,orderedLists:document.querySelectorAll('ol').length})`);
  if(process.argv[2])assert.deepEqual(counts,{tables:6,rules:7,orderedLists:6});
  else assert.deepEqual(counts,{tables:1,rules:1,orderedLists:1});
  const output=path.resolve('artifacts');
  await mkdir(output,{recursive:true});
  await writeFile(path.join(output,'markdown-preview-desktop.png'),(await win.webContents.capturePage()).toPNG());
  win.setSize(420,900);
  await evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
  assert.equal(await evaluate('document.documentElement.scrollWidth<=innerWidth'),true,'Document must fit narrow window');
  assert.equal(await evaluate('document.querySelector("table").scrollWidth>document.querySelector("table").clientWidth'),true,'Report table must scroll instead of squeezing its columns');
  await writeFile(path.join(output,'markdown-preview-narrow.png'),(await win.webContents.capturePage()).toPNG());

  let outbound=0;
  previewSession.webRequest.onBeforeRequest({urls:['https://evil.test/*']},(_request,callback)=>{outbound++;callback({cancel:true});});
  const hostile=await store.write('preview','hostile.md',`<div id="section" style="text-align:center;position:fixed" onclick="window.attacked=true">安全排版</div>
<table><tr><td colspan="2">${'W'.repeat(500)}</td></tr></table>
<a href="#section">内部</a><a href="jav&#x61;script:window.attacked=true">恶意</a>
<script>window.attacked=true</script><img src="https://evil.test/pixel" onerror="window.attacked=true">
<iframe src="https://evil.test/frame"></iframe><style>body{display:none}</style>

- [x] 完成`);
  await win.loadURL(hostile.previewUrl+'?preview=1');
  const safety=await evaluate(`({attacked:!!window.attacked,active:document.querySelectorAll('script,img,iframe,style:not(head style),input').length,align:getComputedStyle(document.getElementById('section')).textAlign,position:getComputedStyle(document.getElementById('section')).position,overflow:document.documentElement.scrollWidth>innerWidth,tableScroll:document.querySelector('table').scrollWidth>document.querySelector('table').clientWidth})`);
  assert.deepEqual(safety,{attacked:false,active:0,align:'center',position:'static',overflow:false,tableScroll:true});
  assert.equal(outbound,0,'Untrusted content must not request external resources');
  // The page CSP must also block scripts added after sanitization.
  await evaluate(`(()=>{const s=document.createElement('script');s.textContent='window.attacked=true';document.body.append(s)})()`);
  assert.equal(await evaluate('!!window.attacked'),false);
  console.log(JSON.stringify({counts,safety,outbound,screenshots:output}));
}).then(()=>finish(0),error=>{console.error(error);return finish(1);});

async function finish(code){
  clearTimeout(deadline);
  if(win&&!win.isDestroyed())win.destroy();
  if(profile)await rm(profile,{recursive:true,force:true});
  app.exit(code);
}
