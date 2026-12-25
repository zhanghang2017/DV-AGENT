import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdir,mkdtemp,rm,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {DesktopHost} from '../dist/desktop/host.js';
import {ToolResults} from '../dist/desktop/tool-results.js';
import {ResourceService} from '../dist/desktop/resource-service.js';
import {address} from '../dist/desktop/tabs.js';
import {bounded} from '../dist/desktop/control.js';
import {parseUpstreamProxy,startResearchNetwork} from '../dist/desktop/research-scope.js';
import {evalPage} from './helpers/eval-page.mjs';

const tabs=()=>({get:id=>{if(id!=='t')throw new Error('closed');return {id,revision:1,view:{webContents:{getURL:()=> 'https://example.test',executeJavaScriptInIsolatedWorld:async()=>({done:true})}}};}});
test('host rejects unknown and stale run ids and disallows unregistered capabilities',async()=>{
  const host=new DesktopHost(tabs(),()=>{},()=>{},()=>false);
  await assert.rejects(host.execute('browser.run',{runId:'unknown',name:'browser_read',args:{}}),/失效/);
  host.register({runId:'r',chatId:'c',tabId:'t'});
  await assert.rejects(host.execute('secret.other',{runId:'r'}),/不支持/);
  await assert.rejects(host.execute('authorization.request',{runId:'r',scope:'mcp:disabled'}),/未启用/);
  host.finish('r');
  await assert.rejects(host.execute('browser.run',{runId:'r',name:'browser_read',args:{}}),/失效/);
});
test('browser_tabs keeps authorized tab metadata while excluding favicons and unshared tabs',async()=>{
  const items=[
    {id:'t',title:'Dashboard',url:'https://example.test',revision:1,view:{webContents:{getURL:()=>'https://example.test',getTitle:()=>'Dashboard'}}},
    {id:'second',title:'Design',url:'https://example.test/design',revision:1,view:{webContents:{getURL:()=>'https://example.test/design',getTitle:()=>'Design'}}},
  ];
  const host=new DesktopHost({items,get:id=>{const found=items.find(x=>x.id===id);if(!found)throw new Error('closed');return found;}},()=>{},()=>{},()=>false);
  host.register({runId:'tabs-run',chatId:'c',tabId:'t'});
  const response=await host.execute('browser.run',{runId:'tabs-run',name:'browser_tabs',args:{action:'list'}});
  assert.equal(response.tabId,'t');
  assert.equal(response.result.action,'list');
  assert.equal(response.result.tabs.length,1);
  assert.equal(response.result.tabs[0].tabId,'t');
  assert.equal(response.result.tabs[0].title,'Dashboard');
  assert.equal('favicon' in response.result.tabs[0],false);
});
test('session permission is revoked on backend reset and abort clears pending authorization',async()=>{
  const host=new DesktopHost(tabs(),()=>{},()=>{},()=>true);
  host.register({runId:'r',chatId:'c',tabId:'t'});
  const first=host.execute('authorization.request',{runId:'r',scope:'mcp:s',detail:'test'});
  host.answer(host.permission.id,'session');await first;
  await host.execute('authorization.request',{runId:'r',scope:'mcp:s'});
  assert.equal(host.permission,undefined);
  host.reset();host.register({runId:'r2',chatId:'c',tabId:'t'});
  const pending=host.execute('authorization.request',{runId:'r2',scope:'mcp:s'});
  assert.ok(host.permission);host.cancel('r2');await assert.rejects(pending);assert.equal(host.permission,undefined);
});

test('MCP grants are scoped to a tool and once grants are never persisted',async()=>{
  const host=new DesktopHost(tabs(),()=>{},()=>{},()=>true);
  host.register({runId:'r',chatId:'c',tabId:'t'});
  const invoke=tool=>host.execute('authorization.request',{runId:'r',server:'s',tool,scope:'mcp-tool:'+JSON.stringify(['s',tool])});
  const read=invoke('read');host.answer(host.permission.id,'session');await read;
  await invoke('read');assert.equal(host.permission,undefined);
  const write=invoke('write');assert.ok(host.permission);host.answer(host.permission.id,'once');await write;
  const again=invoke('write');assert.ok(host.permission);host.answer(host.permission.id,'deny');await assert.rejects(again,/拒绝/);
  host.revokeMcp('s');
  const revoked=invoke('read');assert.ok(host.permission);host.answer(host.permission.id,'once');await revoked;
  host.finish('r');
});
test('tool timeout reports unknown result without retrying',async()=>{
  let calls=0;const operation=()=>{calls++;return new Promise(()=>{});};
  await assert.rejects(bounded(operation(),new AbortController().signal,10),/结果未知/);assert.equal(calls,1);
});

test('changing an MCP directory revokes its grant without clearing other permissions',async()=>{
  const host=new DesktopHost(tabs(),()=>{},()=>{},()=>true);
  host.register({runId:'r',chatId:'c',tabId:'t'});
  const first=host.execute('authorization.request',{runId:'r',scope:'mcp:builtin-filesystem'});
  host.answer(host.permission.id,'session');await first;
  host.revokeMcp('builtin-filesystem');
  const next=host.execute('authorization.request',{runId:'r',scope:'mcp:builtin-filesystem'});
  assert.ok(host.permission);host.answer(host.permission.id,'deny');await assert.rejects(next,/拒绝/);
  host.finish('r');
});

test('Figma download permission is separate from reading and uses a single-use ticket',async()=>{
  let saves=0;
  const host=new DesktopHost(tabs(),()=>{},()=>{},id=>id==='builtin-figma',{
    directory:()=> 'C:/Downloads',save:async()=>{saves++;return true;},
  });
  const runId='figma-run';
  host.register({runId,chatId:'figma-chat',tabId:'t'});
  const read=()=>host.execute('authorization.request',{runId,scope:'mcp:builtin-figma'});
  const tool={runId,server:'builtin-figma',tool:'figma_download_image'};
  const authorize=()=>host.execute('mcp.effect.prepare',{...tool,input:{url:'https://www.figma.com/design/ABC123/Frame?node-id=12-34',saveTo:'downloads'}});
  const save=ticket=>host.execute('mcp.effect.complete',{...tool,ticket,result:{structuredContent:{
    downloadUrl:'https://assets.example.test/signed',filename:'figma-ABC123-12-34.png',saveTo:'downloads'
  }}});
  const reading=read();host.answer(host.permission.id,'session');await reading;
  const denied=authorize();
  assert.equal(host.permission.scope,'mcp-effect:builtin-figma:figma_download_image');
  assert.match(host.permission.detail,/12:34[\s\S]*C:\/Downloads/);
  host.answer(host.permission.id,'deny');await assert.rejects(denied,/拒绝/);
  await assert.rejects(save('unused'),/尚未授权/);
  assert.equal(saves,0);
  const approved=authorize();host.answer(host.permission.id,'session');
  const ticket=await approved;
  const done=await save(ticket);
  assert.equal(done,true);
  await assert.rejects(save(ticket),/尚未授权/);
  assert.equal(saves,1);
  host.revokeMcp('builtin-figma');
  const nextRead=read();assert.ok(host.permission);host.answer(host.permission.id,'once');await nextRead;
  const nextDownload=authorize();assert.ok(host.permission);host.answer(host.permission.id,'deny');await assert.rejects(nextDownload,/拒绝/);
});

test('Figma batch export defaults to ResourceService with idempotent sourceKey and never touches Downloads',async()=>{
  const dir=await mkdtemp(path.join(tmpdir(),'dv-host-figma-res-'));
  try{
    const resources=new ResourceService(path.join(dir,'resources'));
    let downloadSaves=0;
    const pngBytes=Buffer.from([0x89,0x50,0x4e,0x47,0x0d,0x0a,0x1a,0x0a,0,0,0,13,73,72,68,82,0,0,0,1,0,0,0,1,8,2,0,0,0,144,119,83,222]);
    const host=new DesktopHost(
      tabs(),()=>{},()=>{},id=>id==='builtin-figma',
      {
        directory:()=> 'C:/Downloads',
        save:async()=>{downloadSaves++;return {filename:'unused.png',path:'C:/Downloads/unused.png'};},
        fetchBytes:async()=>pngBytes,
      },
      undefined,()=>false,undefined,undefined,undefined,undefined,resources,
    );
    const runId='figma-batch-run';
    host.register({runId,chatId:'figma-batch-chat',tabId:'t',profileId:'prof-1'});
    const tool={runId,server:'builtin-figma',tool:'figma_download_image'};
    const prep=host.execute('mcp.effect.prepare',{...tool,input:{url:'https://www.figma.com/design/ABC123/Frame',nodeIds:['20:10','20:11']}});
    assert.match(host.permission.detail,/批量导出[\s\S]*20:10, 20:11[\s\S]*受控任务资源区/);
    host.answer(host.permission.id,'session');
    const ticket1=await prep;
    const batch1=await host.execute('mcp.effect.complete',{...tool,ticket:ticket1,result:{structuredContent:{
      saveTo:'resource',
      items:[
        {nodeId:'20:10',downloadUrl:'https://assets.example.test/a.png',filename:'figma-ABC123-20-10.png',sourceKey:'figma:ABC123:20:10@2',purpose:'asset',isReference:false},
        {nodeId:'20:11',downloadUrl:'https://assets.example.test/b.png',filename:'figma-ABC123-20-11.png',sourceKey:'figma:ABC123:20:11@2',purpose:'asset',isReference:false},
      ],
    }}});
    assert.equal(downloadSaves,0);
    assert.equal(batch1.saveTo,'resource');
    assert.equal(batch1.purpose,'asset');
    assert.equal(batch1.isReference,false);
    assert.equal(batch1.count,2);
    assert.ok(batch1.items[0].resourceId);
    assert.equal(batch1.items[0].purpose,'asset');
    assert.equal(batch1.items[0].isReference,false);

    // Re-exporting same nodeId@scale reuses identical resourceId via sourceKey
    const ticket2=await host.execute('mcp.effect.prepare',{...tool,input:{url:'https://www.figma.com/design/ABC123/Frame?node-id=20-10'}});
    const single=await host.execute('mcp.effect.complete',{...tool,ticket:ticket2,result:{structuredContent:{
      saveTo:'resource',
      nodeId:'20:10',downloadUrl:'https://assets.example.test/a.png',filename:'figma-ABC123-20-10.png',sourceKey:'figma:ABC123:20:10@2',purpose:'asset',isReference:false,
    }}});
    assert.equal(single.resourceId,batch1.items[0].resourceId);
    assert.equal(downloadSaves,0);

    // Resource is readable as base64 image via unified resource.read
    const readBack=await host.execute('resource.read',{runId,resourceId:single.resourceId,encoding:'base64'});
    assert.equal(readBack.mimeType,'image/png');
    assert.equal(readBack.dataBase64,pngBytes.toString('base64'));
    host.finish(runId);
  }finally{
    await rm(dir,{recursive:true,force:true});
  }
});

test('a second package registers PNG effects and keeps tickets bound to its tool and task',async()=>{
  const {packageRuntime}=await import('../dist/desktop/builtin-packages.js');
  const effect={prepare:args=>'Export '+args.page,transfer:result=>({url:result.asset,filename:'report.png'})};
  const pkg={id:'reports',folder:'reports',skill:{name:'Reports',command:'/reports',tools:['read_report']},
    service:{name:'Reports',provider:'reports',entry:'scripts/server.mjs',effects:{render_report:effect,other:effect}}};
  const registry=[pkg],saved=[];
  const {mcp:[server]}=packageRuntime({mcp:[{id:pkg.id,type:'builtin',provider:pkg.service.provider}]},process.execPath,'packages',registry);
  assert.deepEqual(server.effectTools,['render_report','other']);
  const host=new DesktopHost(tabs(),()=>{},()=>{},id=>id===pkg.id,{
    directory:()=> 'C:/Downloads',save:async(url,filename,signal)=>{
      assert.equal(signal.aborted,false);saved.push(url);return {filename,path:'C:/Downloads/'+filename};
    }
  },registry);
  const identity={runId:'first',server:pkg.id,tool:'render_report'};
  host.register({runId:identity.runId,chatId:'chat',tabId:'t'});
  const prepare=()=>host.execute('mcp.effect.prepare',{...identity,input:{page:'overview'}});
  const prepareCall=prepare();
  assert.match(host.permission.detail,/Export overview/);
  host.answer(host.permission.id,'once');
  const ticket=await prepareCall;
  const result={asset:'https://reports.example.test/asset?private=fixture'};
  await assert.rejects(host.execute('mcp.effect.complete',{...identity,tool:'other',ticket,result}),/尚未授权/);
  assert.deepEqual(await host.execute('mcp.effect.complete',{...identity,ticket,result}),{filename:'report.png',path:'C:/Downloads/report.png'});
  assert.deepEqual(saved,[result.asset]);
  const pending=prepare();host.answer(host.permission.id,'once');
  const cancelled=await pending;
  host.finish(identity.runId);
  host.register({runId:'next',chatId:'chat',tabId:'t'});
  await assert.rejects(host.execute('mcp.effect.complete',{...identity,runId:'next',ticket:cancelled,result}),/尚未授权/);
});
test('cross-origin redirect during browser_navigate stops before an unapproved request',async()=>{
  const {EventEmitter}=await import('node:events');
  const wc=new EventEmitter();
  const user={id:'t',url:'https://start.test/page'};
  const work={id:'work',url:'',revision:1,view:{webContents:wc}};
  wc.getURL=()=>work.url;
  const mockTabs={
    active:'t',
    get:id=>id==='t'?user:work,
    create:()=>work.id,
    navigate:async(id,url)=>{
      let stopped=false;
      wc.emit('will-redirect',{preventDefault(){stopped=true;}},'https://redirected.test/secret',false,true);
      assert.equal(stopped,true);
      work.url=url;
    },
  };
  const scopes=[];
  const host=new DesktopHost(mockTabs,()=>{
    if(host.permission){scopes.push(host.permission.scope);host.answer(host.permission.id,'once');}
  },()=>{},()=>false);
  host.register({runId:'r',chatId:'c',tabId:'t'});
  await assert.rejects(host.execute('browser.run',{runId:'r',name:'browser_tabs',args:{action:'new',url:'https://start.test/page'}}),
    {code:'WEB_REDIRECT_OUT_OF_SCOPE'});
  assert.deepEqual(scopes,['browser-op:tabs','web:https://start.test']);
  assert.equal(user.url,'https://start.test/page');
});

test('figma readOutline formats compact tree and filters by query and region',async()=>{
  const {createFigmaReader}=await import('../dist/defaults/skills/figma/scripts/reader.mjs');
  const doc={
    id:'1:1',name:'Page',type:'FRAME',absoluteBoundingBox:{x:0,y:0,width:1440,height:900},
    children:[
      {id:'1:2',name:'Header',type:'FRAME',absoluteBoundingBox:{x:0,y:0,width:1440,height:80},children:[
        {id:'1:3',name:'LoginBtn',type:'TEXT',characters:'登录',absoluteBoundingBox:{x:1300,y:20,width:80,height:32}}
      ]},
      {id:'1:4',name:'Sidebar',type:'FRAME',absoluteBoundingBox:{x:0,y:80,width:240,height:820},children:[
        {id:'1:5',name:'MenuLabel',type:'TEXT',characters:'概览',absoluteBoundingBox:{x:20,y:100,width:100,height:24}}
      ]}
    ]
  };
  const fetcher=async()=>new Response(JSON.stringify({name:'App',nodes:{'1:1':{document:doc}}}),{status:200});
  const reader=createFigmaReader({token:'tok',fetcher});
  const full=await reader.readOutline({url:'https://www.figma.com/design/ABC123/App?node-id=1-1'});
  assert.match(full.outline,/\[1:2\] FRAME "Header"/);
  assert.match(full.outline,/  \[1:3\] TEXT "LoginBtn" .* text:"登录"/);
  const byQuery=await reader.readOutline({url:'https://www.figma.com/design/ABC123/App?node-id=1-1',query:'登录'});
  assert.match(byQuery.outline,/\[1:2\] FRAME "Header"/);
  assert.match(byQuery.outline,/\[1:3\] TEXT "LoginBtn"/);
  assert.doesNotMatch(byQuery.outline,/Sidebar/);
  const byRegion=await reader.readOutline({url:'https://www.figma.com/design/ABC123/App?node-id=1-1',region:{x:0,y:80,width:300,height:200}});
  assert.match(byRegion.outline,/\[1:4\] FRAME "Sidebar"/);
  assert.doesNotMatch(byRegion.outline,/LoginBtn/);
});

test('address bar search encodes user input',()=>{
  const url=new URL(address('电子 文档 & API'));
  assert.equal(url.origin,'https://www.bing.com');
  assert.equal(url.searchParams.get('q'),'电子 文档 & API');
});

test('retired browser_search cannot prompt for permission or navigate the user tab',async()=>{
  const tab={id:'original',url:'https://example.test/'};
  const host=new DesktopHost({get:()=>tab},()=>{},()=>{},()=>false);
  host.register({runId:'search-run',chatId:'chat',tabId:tab.id});
  await assert.rejects(host.execute('browser.run',{
    runId:'search-run',name:'browser_search',args:{query:'Electron'}
  }),{code:'TOOL_NOT_ALLOWED'});
  assert.equal(host.permission,undefined);
  assert.equal(tab.url,'https://example.test/');
});

test('browser_evaluate uses official Playwright MCP provider with origin authorization and stale-page checks',async()=>{
  const f=evalPage();
  const tab={id:'t',revision:1,view:{webContents:f.page}};
  const tabsMock={
    items:[tab],
    get:()=>tab,
    getCdpTargetId:async()=>'cdp-t',
  };
  const host=new DesktopHost(tabsMock,()=>{},()=>{},()=>false);
  host.setBrowserProvider({
    listTools:async()=>[{name:'browser_evaluate',inputSchema:{type:'object',properties:{function:{type:'string'}},required:['function']}}],
    call:async(target,name,args,_signal,context)=>{
      context?.verifyTarget?.();
      if(args.function==='() => document.title')return {source:'official_playwright_mcp',tool:name,tabId:target.tabId,executionState:'completed',content:[{type:'text',text:'Fixture'}]};
      if(args.function==='() => 42')return {source:'official_playwright_mcp',tool:name,tabId:target.tabId,executionState:'completed',content:[{type:'text',text:'42'}]};
      throw Object.assign(new Error('sdk missing'),{code:'PLAYWRIGHT_MCP_TOOL_ERROR',phase:'failed',executionStarted:true});
    },
    release:async()=>{},
    invalidateTab:()=>{},
  });
  host.register({runId:'eval-run',chatId:'c',tabId:'t'});
  const execute=args=>host.execute('browser.run',{runId:'eval-run',name:'browser_evaluate',args});

  const pending=execute({function:'() => document.title'});
  await new Promise(r=>setTimeout(r,10));
  assert.equal(host.permission.scope,'browser-op:interact');
  assert.equal(Boolean(host.permission.critical),false);
  host.answer(host.permission.id,'once');
  await new Promise(r=>setTimeout(r,10));
  assert.equal(host.permission.scope,'web-eval:https://designer.test');
  assert.equal(Boolean(host.permission.critical),false);
  host.answer(host.permission.id,'session');
  const result=await pending;
  assert.equal(result.result.content[0].text,'Fixture');
  assert.equal((await execute({function:'() => 42'})).result.content[0].text,'42');
  await assert.rejects(execute({function:'() => window.sdk.getState()'}),e=>e.executionStarted===true);

  host.finish('eval-run');
  host.register({runId:'stale',chatId:'new-chat',tabId:'t'});
  const stale=host.execute('browser.run',{runId:'stale',name:'browser_evaluate',args:{function:'() => 1+1'}});
  await new Promise(r=>setTimeout(r,10));
  tab.revision++;
  host.answer(host.permission.id,'once');
  await assert.rejects(stale,e=>e.executionStarted===false&&e.code==='STALE_PAGE_REVISION');
});

test('full_access skips routine eval authorization but confirms critical file uploads',async t=>{
  const f=evalPage();
  let fullAccess=false;
  const dir=await mkdtemp(path.join(tmpdir(),'dv-fa-upload-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const uploadFile=path.join(dir,'doc.txt');
  await writeFile(uploadFile,'payload','utf8');
  const tab={id:'t',revision:1,view:{webContents:f.page}};
  const tabsMock={items:[tab],get:()=>tab,getCdpTargetId:async()=>'cdp-t'};
  const host=new DesktopHost(tabsMock,()=>{},()=>{},()=>true,undefined,undefined,()=>fullAccess);
  host.setBrowserProvider({
    listTools:async()=>[{name:'browser_evaluate',inputSchema:{}},{name:'browser_file_upload',inputSchema:{}}],
    call:async(target,name,args,_signal,context)=>{
      context?.verifyTarget?.();
      return {source:'official_playwright_mcp',tool:name,tabId:target.tabId,executionState:'completed',content:[{type:'text',text:JSON.stringify(args)}]};
    },
    release:async()=>{},
    invalidateTab:()=>{},
  });
  host.register({runId:'fa-run',chatId:'c',tabId:'t'});
  const routine=host.execute('authorization.request',{runId:'fa-run',scope:'mcp:fixture',detail:'fixture'});
  assert.ok(host.permission);fullAccess=true;host.grantPending();await routine;
  assert.equal(host.permission,undefined);
  // In full_access mode, routine browser-op:interact and web-eval:* confirmations are skipped
  const evalResult=await host.execute('browser.run',{runId:'fa-run',name:'browser_evaluate',args:{function:'() => 2'}});
  assert.equal(evalResult.result.executionState,'completed');
  assert.equal(host.permission,undefined);
  // Truly critical operations (such as file upload) still prompt and cannot be bypassed by grantPending
  const pendingUpload=host.execute('browser.run',{runId:'fa-run',name:'browser_file_upload',args:{paths:[uploadFile]}});
  await new Promise(r=>setTimeout(r,20));
  assert.ok(host.permission?.scope.startsWith('file-upload:https://designer.test'));
  assert.equal(host.permission.critical,true);
  host.grantPending();
  assert.ok(host.permission);
  host.answer(host.permission.id,'once');
  assert.equal((await pendingUpload).result.executionState,'completed');
  fullAccess=false;
  const promptAgain=host.execute('authorization.request',{runId:'fa-run',scope:'mcp:another',detail:'fixture'});
  assert.ok(host.permission);host.answer(host.permission.id,'deny');await assert.rejects(promptAgain);
});

test('host offloads large tool results, supports slicing/querying and isolates across conversations',async t=>{
  const dir=await mkdtemp(path.join(tmpdir(),'dv-tool-results-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const store=new ToolResults(dir);
  const host=new DesktopHost(tabs(),()=>{},()=>{},()=>false,undefined,undefined,()=>true,undefined,store);
  host.register({runId:'r1',chatId:'chat-a',tabId:'t'});
  const body='prefix '.repeat(500)+'TARGET_COLOR:#ea8c26 '+'suffix '.repeat(500);
  const saved=await host.execute('toolResult.save',{runId:'r1',tool:'figma_get_node',content:body});
  assert.equal(saved.totalChars,body.length);

  const page1=await host.execute('toolResult.read',{runId:'r1',ref:saved.ref,offset:0,limit:400});
  assert.equal(page1.content.length,400);
  assert.equal(page1.hasMore,true);

  const searched=await host.execute('toolResult.read',{runId:'r1',ref:saved.ref,query:'target_color'});
  assert.equal(searched.matchCount,1);
  assert.match(searched.content,/TARGET_COLOR:#ea8c26/);

  const multiTermSearched=await host.execute('toolResult.read',{runId:'r1',ref:saved.ref,query:'prefix TARGET_COLOR missing_word'});
  assert.ok(multiTermSearched.matchCount>=1);
  assert.match(multiTermSearched.content,/TARGET_COLOR:#ea8c26/);
  host.finish('r1');

  host.register({runId:'r2',chatId:'chat-b',tabId:'t'});
  await assert.rejects(host.execute('toolResult.read',{runId:'r2',ref:saved.ref}),/不存在/);
  host.finish('r2');
});

test('host permissionFor isolates pending prompts per tab and chat and opens search tabs in background',async()=>{
  const createCalls=[];
  const pages=new Map([['tab-1','https://example.test/']]);
  const fakeTabs={
    get:(id)=>({id,revision:1,view:{webContents:{getURL:()=>pages.get(id)??'https://example.test/'}}}),
    create:(url,options)=>{createCalls.push({url,options});return 'bg-tab';},
    navigate:async(id,url)=>{pages.set(id,url);},
    select:()=>{throw new Error('should not select background tab');},
  };
  const host=new DesktopHost(fakeTabs,()=>{},()=>{},()=>false);
  host.register({runId:'run-1',chatId:'chat-1',tabId:'tab-1'});
  const pending=host.execute('browser.run',{runId:'run-1',name:'browser_tabs',args:{action:'new',url:'https://bg.example/'}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(host.permissionFor('tab-1','chat-1')?.runId,'run-1');
  assert.equal(host.permissionFor('tab-1','chat-1')?.scope,'browser-op:tabs');
  assert.equal(host.permissionFor('tab-2','chat-2'),undefined);
  assert.equal(host.permissionFor('tab-2'),undefined);
  host.answer(host.permission.id,'once');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(host.permissionFor('tab-1','chat-1')?.scope,'web:https://bg.example');
  host.answer(host.permission.id,'once');
  const res=await pending;
  assert.equal(res.tabId,'bg-tab');
  assert.deepEqual(createCalls,[{url:'',options:{activate:false,agentWork:true}}]);
  assert.equal(host.permissionFor('tab-1','chat-1'),undefined);
  host.finish('run-1');
});

test('host tab.createIsolated isolates worker browser.run and cleans up via tab.closeIsolated',async()=>{
  const items=[{id:'tab-main',hidden:false,url:'https://main.test/',revision:1,view:{webContents:{getURL:()=>'https://main.test/'}}}];
  const closed=[];
  let seq=0;
  const fakeTabs={
    items,
    get:(id)=>{
      const found=items.find(t=>t.id===id);
      if(!found)throw new Error('目标标签已关闭');
      return found;
    },
    create:(_url,options)=>{
      const id=`iso-${++seq}`;
      items.push({id,hidden:Boolean(options?.hidden),url:'',revision:1,view:{webContents:{getURL:()=>items.find(t=>t.id===id)?.url||''}}});
      return id;
    },
    navigate:async(id,url)=>{const found=items.find(t=>t.id===id);if(found)found.url=url;return {url};},
    close:(id)=>{closed.push(id);const idx=items.findIndex(t=>t.id===id);if(idx>=0)items.splice(idx,1);},
    select:()=>{throw new Error('should not switch foreground tab');},
  };
  const host=new DesktopHost(fakeTabs,()=>{if(host.permission)host.answer(host.permission.id,'once');},()=>{},()=>false);
  host.builtinMcp.register({
    id:'playwright',name:'Playwright MCP',version:'0.0.88',status:'ready',
    connect:async()=>{},
    listTools:async()=>[{name:'browser_navigate',inputSchema:{}},{name:'browser_snapshot',inputSchema:{}}],
    call:async(target,name,callArgs)=>{
      if(name==='browser_navigate')await fakeTabs.navigate(target.tabId,callArgs.url);
      return {source:'official_playwright_mcp',tool:name,tabId:target.tabId,content:[{type:'text',text:'ok'}]};
    },
    release:async()=>{},dispose:async()=>{},
  });
  host.register({runId:'run-iso',chatId:'chat-iso',tabId:'tab-main'});

  await assert.rejects(host.execute('tab.createIsolated',{runId:'run-iso:worker:w1'}),/先确认/);
  host.setResearchScope('run-iso',['https://one.example','https://two.example']);
  const iso1=await host.execute('tab.createIsolated',{runId:'run-iso:worker:w1'});
  const iso2=await host.execute('tab.createIsolated',{runId:'run-iso:worker:w2'});
  assert.notEqual(iso1.tabId,iso2.tabId);
  assert.equal(items.find(t=>t.id===iso1.tabId)?.hidden,true);

  for(const extra of [{target:'new'},{showInTabBar:true},{activate:true}]){
    await assert.rejects(host.execute('browser.run',{runId:'run-iso:worker:w1',name:'browser_navigate',args:{url:'https://one.example/',...extra}}),/自己的后台标签页/);
    assert.equal(items.length,3);
    assert.equal(items.find(t=>t.id===iso1.tabId)?.url,'');
  }
  const nav1=await host.execute('browser.run',{runId:'run-iso:worker:w1',name:'browser_navigate',args:{url:'https://one.example/'}});
  const nav2=await host.execute('browser.run',{runId:'run-iso:worker:w2',name:'browser_navigate',args:{url:'https://two.example/'}});
  assert.equal(nav1.tabId,iso1.tabId);
  assert.equal(nav2.tabId,iso2.tabId);
  assert.equal(items.find(t=>t.id==='tab-main')?.url,'https://main.test/');
  await assert.rejects(host.execute('browser.run',{runId:'run-iso:worker:w1',name:'browser_snapshot',args:{tabId:iso2.tabId}}),/自己的后台标签页/);
  await assert.rejects(host.execute('browser.run',{runId:'run-iso:worker:w1',name:'browser_snapshot',args:{tabId:'tab-main'}}),/自己的后台标签页/);
  await assert.rejects(host.execute('browser.run',{runId:'run-iso:worker:w1',name:'browser_navigate',args:{url:'https://outside.example/'}}),/超出已确认/);

  await host.execute('tab.closeIsolated',{runId:'run-iso:worker:w1'});
  await assert.rejects(host.execute('browser.run',{runId:'run-iso:worker:w1',name:'browser_snapshot',args:{}}),/已分配调研标签页/);
  assert.deepEqual(closed,[iso1.tabId]);
  host.finish('run-iso');
  assert.deepEqual(closed,[iso1.tabId,iso2.tabId]);
});

test('host research.lock blocks web tools despite existing session permissions and requires 2xx + matching revision for evidence',async()=>{
  let nextId=1;
  const makePage=(initialUrl='https://one.example/')=>{
    let url=initialUrl;
    return {
      getURL:()=>url,
      setURL:u=>{url=u;},
      getTitle:()=>'Doc Page',
      isDestroyed:()=>false,
      executeJavaScriptInIsolatedWorld:async(_w,[{code}])=>{
        if(code.includes('outerHTML'))return '<article><h1>MDN</h1><p>GET and HEAD comparison body text.</p></article>';
        return {url,title:'Doc Page',text:'GET and HEAD comparison body text.',elements:[]};
      },
      executeJavaScript:async()=>[],
    };
  };
  const items=[{id:'tab-main',revision:1,url:'https://one.example/',view:{webContents:makePage('https://one.example/')},error:''}];
  const fakeTabs={
    active:'tab-main',
    items,
    state:()=>items.map(({id,url,title})=>({id,url,title:title||''})),
    get:id=>{const t=items.find(x=>x.id===id);if(!t)throw new Error('Missing tab');return t;},
    create:(_url,opts={})=>{
      const id='iso-'+(nextId++);
      const wc=makePage('about:blank');
      items.push({id,revision:1,url:'about:blank',hidden:Boolean(opts.hidden),view:{webContents:wc},error:'',lastMainResponse:undefined});
      return id;
    },
    navigate:async(id,href)=>{
      const t=items.find(x=>x.id===id);
      t.revision++;
      t.url=href;
      t.view.webContents.setURL(href);
      t.error='';
      t.lastMainResponse={url:href,statusCode:href.includes('/404')?404:href.includes('/403')?403:200,revision:t.revision};
    },
    close:id=>{const idx=items.findIndex(x=>x.id===id);if(idx>=0)items.splice(idx,1);},
    select:()=>{throw new Error('should not switch foreground tab');},
  };
  const host=new DesktopHost(fakeTabs,()=>{if(host.permission)host.answer(host.permission.id,'session');},()=>{},()=>false);
  host.builtinMcp.register({
    id:'playwright',name:'Playwright MCP',version:'0.0.88',status:'ready',
    connect:async()=>{},
    listTools:async()=>[],
    call:async(target,name,callArgs)=>{
      if(name==='browser_navigate')await fakeTabs.navigate(target.tabId,callArgs.url);
      return {url:fakeTabs.get(target.tabId).url,title:'Doc Page',text:'GET and HEAD comparison body text.'};
    },
    release:async()=>{},dispose:async()=>{},
  });
  host.register({runId:'run-lock',chatId:'chat-lock',tabId:'tab-main'});

  // Pre-grant session permission on one.example via an initial read before research lock
  await host.execute('browser.run',{runId:'run-lock',name:'browser_navigate',args:{url:'https://one.example/'}});
  // Lock research before confirmation -> all web/browser tools + tab.createIsolated must be blocked
  await host.execute('research.lock',{runId:'run-lock',locked:true});
  await assert.rejects(host.execute('tab.createIsolated',{runId:'run-lock:worker:w1'}),/先确认/);
  await assert.rejects(host.execute('browser.run',{runId:'run-lock',name:'browser_snapshot',args:{}}),/确认前已锁定/);
  await assert.rejects(host.execute('browser.run',{runId:'run-lock',name:'web_search',args:{query:'MDN GET HEAD'}}),/确认前已锁定/);

  // Approve scope -> unlock & allow isolated worker tab
  host.setResearchScope('run-lock',['https://one.example']);
  const iso=await host.execute('tab.createIsolated',{runId:'run-lock:worker:w1'});
  const tab=items.find(t=>t.id===iso.tabId);

  // 2xx response produces researchEvidence with statusCode & revision
  await host.execute('browser.run',{runId:'run-lock:worker:w1',name:'browser_navigate',args:{url:'https://one.example/ok'}});
  const okRead=await host.execute('browser.run',{runId:'run-lock:worker:w1',name:'browser_snapshot',args:{}});
  assert.equal(okRead.result.researchEvidence?.statusCode,200);
  assert.equal(okRead.result.researchEvidence?.origin,'https://one.example');
  assert.equal(okRead.result.researchEvidence?.revision,tab.revision);

  // 404 / 403 responses do NOT produce researchEvidence
  await host.execute('browser.run',{runId:'run-lock:worker:w1',name:'browser_navigate',args:{url:'https://one.example/404'}});
  const notFoundRead=await host.execute('browser.run',{runId:'run-lock:worker:w1',name:'browser_snapshot',args:{}});
  assert.equal(notFoundRead.result.researchEvidence,undefined);
  assert.match(notFoundRead.result.evidenceError,/404/);

  await host.execute('browser.run',{runId:'run-lock:worker:w1',name:'browser_navigate',args:{url:'https://one.example/403'}});
  const forbiddenRead=await host.execute('browser.run',{runId:'run-lock:worker:w1',name:'browser_snapshot',args:{}});
  assert.equal(forbiddenRead.result.researchEvidence,undefined);
  assert.match(forbiddenRead.result.evidenceError,/403/);

  // Stale revision (mismatch between tab.revision and lastMainResponse.revision) does NOT produce researchEvidence
  await host.execute('browser.run',{runId:'run-lock:worker:w1',name:'browser_navigate',args:{url:'https://one.example/ok2'}});
  tab.lastMainResponse={url:'https://one.example/ok2',statusCode:200,revision:tab.revision-1};
  const staleRead=await host.execute('browser.run',{runId:'run-lock:worker:w1',name:'browser_snapshot',args:{}});
  assert.equal(staleRead.result.researchEvidence,undefined);
  assert.match(staleRead.result.evidenceError,/有效 HTTP 响应/);

  host.finish('run-lock');
});

test('parseUpstreamProxy skips DIRECT and selfPort and startResearchNetwork blocks disallowed CONNECT',async()=>{
  assert.equal(parseUpstreamProxy('DIRECT'),null);
  assert.deepEqual(parseUpstreamProxy('PROXY 127.0.0.1:7890; DIRECT'),{host:'127.0.0.1',port:7890});
  assert.deepEqual(parseUpstreamProxy('PROXY 127.0.0.1:12345; PROXY 127.0.0.1:7890',12345),{host:'127.0.0.1',port:7890});
  assert.equal(parseUpstreamProxy('SOCKS5 127.0.0.1:1080'),null);

  let proxyRule='';
  const fakeSession={async setProxy(cfg){proxyRule=cfg.proxyRules;}};
  const netState=startResearchNetwork(
    fakeSession,
    {origins:['https://allowed.example']},
    async()=>'PROXY 127.0.0.1:7890'
  );
  try{
    await netState.ready;
    assert.match(proxyRule,/^http:\/\/127\.0\.0\.1:\d+$/);
    const port=Number(proxyRule.split(':').pop());
    const netMod=await import('node:net');
    const status=await new Promise((resolve,reject)=>{
      const sock=netMod.connect(port,'127.0.0.1',()=>{
        sock.write('CONNECT blocked.example:443 HTTP/1.1\r\nHost: blocked.example:443\r\n\r\n');
      });
      sock.once('data',chunk=>resolve(chunk.toString('utf8').split('\r\n')[0]));
      sock.once('error',reject);
    });
    assert.match(status,/403 Forbidden/);
  }finally{
    await netState.close();
  }
});

test('host routes browser_screenshot(tabId) to explicit target tab and normalizeExecutionLimits preserves explicit keep=4',async()=>{
  const {normalizeExecutionLimits,DEFAULT_TOOL_CLEAR_LIMITS}=await import('../dist/desktop/data-validation.js');
  assert.equal(DEFAULT_TOOL_CLEAR_LIMITS.toolClearKeepRecent,6);
  const explicitFour=normalizeExecutionLimits({maxActiveMs:0,maxModelRequests:0,toolClearKeepRecent:4});
  assert.equal(explicitFour.toolClearKeepRecent,4);
  const defaultSix=normalizeExecutionLimits({maxActiveMs:0,maxModelRequests:0,toolClearKeepRecent:6});
  assert.equal(defaultSix.toolClearKeepRecent,undefined);

  // P1-1: browser_screenshot with explicit tabId routes lock and execution to tab-b, not active tab-a
  const capturedTargets=[];
  const tabMap=new Map([
    ['tab-a',{id:'tab-a',revision:1,view:{webContents:{getURL:()=>'https://a.example/'}}}],
    ['tab-b',{id:'tab-b',revision:1,view:{webContents:{getURL:()=>'https://b.example/'}}}],
  ]);
  const fakeTabs={
    items:[...tabMap.values()],
    active:'tab-a',
    get:id=>{const t=tabMap.get(id);if(!t)throw new Error('no tab');return t;},
  };
  const host=new DesktopHost(fakeTabs,()=>{},()=>{},()=>false,undefined,undefined,()=>true);
  host.setBrowserProvider({
    listTools:async()=>[],
    call:async(target,name,toolArgs)=>{
      capturedTargets.push({name,tabId:target.tabId,argTabId:toolArgs.tabId});
      return {path:'/tmp/shot-b.png',url:'https://b.example/',tabId:target.tabId,content:[]};
    },
    release:async()=>{},
  });
  host.register({runId:'r-shot-route',chatId:'c-shot',tabId:'tab-a'});
  host.actives.get('r-shot-route').sharedTabGrants.set('tab-b','https://b.example');
  const res=await host.execute('browser.run',{runId:'r-shot-route',name:'browser_take_screenshot',args:{tabId:'tab-b',scale:'css'}});
  assert.equal(capturedTargets.length,1);
  assert.equal(capturedTargets[0].tabId,'tab-b');
  assert.equal(res.result.tabId,'tab-b');

  // Unshared tab-c must be rejected
  tabMap.set('tab-c',{id:'tab-c',revision:1,view:{webContents:{getURL:()=>'https://c.example/'}}});
  await assert.rejects(
    host.execute('browser.run',{runId:'r-shot-route',name:'browser_take_screenshot',args:{tabId:'tab-c',scale:'css'}}),
    /未授权|只允许|共享/
  );
  host.finish('r-shot-route');
});

test('host revalidates shared tab grant inside tab lock to prevent navigation race in full-access mode',async()=>{
  let tabBUrl='https://b.example/start';
  const tabMap=new Map([
    ['tab-a',{id:'tab-a',revision:1,view:{webContents:{getURL:()=>'https://a.example/'}}}],
    ['tab-b',{id:'tab-b',revision:1,view:{webContents:{getURL:()=>tabBUrl}}}],
  ]);
  const fakeTabs={
    items:[...tabMap.values()],
    active:'tab-a',
    get:id=>{const t=tabMap.get(id);if(!t)throw new Error('no tab');return t;},
  };
  let releaseFirst;
  const firstEntered=new Promise(resolve=>{releaseFirst=resolve;});
  let continueFirst;
  const firstGate=new Promise(resolve=>{continueFirst=resolve;});
  let shotCount=0;
  // fullAccess = () => true
  const host=new DesktopHost(fakeTabs,()=>{},()=>{},()=>true,undefined,undefined,()=>true);
  host.setBrowserProvider({
    listTools:async()=>[],
    call:async(target,name)=>{
      if(name==='browser_snapshot'){
        releaseFirst();
        await firstGate;
        return {url:tabBUrl,content:[{type:'text',text:'ok'}]};
      }
      shotCount++;
      return {path:'/tmp/shot-b.png',url:tabBUrl,tabId:target.tabId,content:[]};
    },
    release:async()=>{},
  });
  host.register({runId:'r-race',chatId:'c-race',tabId:'tab-a'});
  host.actives.get('r-race').sharedTabGrants.set('tab-b','https://b.example');

  // 1. First request acquires tab-b lock
  const p1=host.execute('browser.run',{runId:'r-race',name:'browser_snapshot',args:{tabId:'tab-b'}});
  await firstEntered;

  // 2. Second request passes pre-lock check and queues on tab-b lock
  const p2=host.execute('browser.run',{runId:'r-race',name:'browser_take_screenshot',args:{tabId:'tab-b',scale:'css'}});

  // 3. While p2 waits on the lock, tab-b navigates to another origin
  tabBUrl='https://evil.other/secret';
  continueFirst();

  // p1 also fails post-run recheck (tab navigated away before returning)
  await assert.rejects(p1,/共享标签页|未授权|失效/);
  // p2 must be rejected after acquiring lock; screenshot must never execute
  await assert.rejects(p2,/共享标签页|未授权|失效/);
  assert.equal(shotCount,0);

  // After revocation, ALL browser tools targeting the revoked shared tab are blocked even in full_access mode
  host.actives.get('r-race').target.tabId='tab-b';
  for(const [toolName,toolArgs] of [
    ['browser_click',{target:'e1'}],
    ['browser_navigate',{url:'https://evil.other/next'}],
    ['browser_wait_for',{time:1}],
    ['browser_evaluate',{function:'() => 1'}],
    ['browser_snapshot',{}],
    ['browser_take_screenshot',{scale:'css'}],
  ]){
    await assert.rejects(
      host.execute('browser.run',{runId:'r-race',name:toolName,args:toolArgs}),
      /共享标签页|未授权|失效|控制权/
    );
  }
  host.finish('r-race');
});

test('tab.state returns live revision, sha256 pageKey, closed and revoked status without side effects',async()=>{
  const {createHash}=await import('node:crypto');
  const expectedKey=u=>createHash('sha256').update(u.split('#')[0]).digest('hex');
  let tabBUrl='https://b.example/view?id=1#frag';
  const tabA={id:'tab-a',url:'https://a.example/page#top',revision:3,view:{webContents:{getURL:()=>'https://a.example/page#top'}}};
  const tabB={id:'tab-b',url:tabBUrl,revision:7,view:{webContents:{getURL:()=>tabBUrl}}};
  const tabs={items:[tabA,tabB],get:id=>tabs.items.find(t=>t.id===id)};
  const host=new DesktopHost(tabs,()=>{},()=>{},()=>false);
  host.register({runId:'r-state',chatId:'c-state',tabId:'tab-a'});
  host.actives.get('r-state').sharedTabGrants.set('tab-b','https://b.example');

  const stA=await host.execute('tab.state',{runId:'r-state'});
  assert.equal(stA.tabId,'tab-a');
  assert.equal(stA.exists,true);
  assert.equal(stA.closed,false);
  assert.equal(stA.accessible,true);
  assert.equal(stA.revision,3);
  assert.equal(stA.pageRevision,3);
  assert.equal(stA.pageKey,expectedKey('https://a.example/page#top'));

  const stB=await host.execute('tab.state',{runId:'r-state',tabId:'tab-b'});
  assert.equal(stB.accessible,true);
  assert.equal(stB.revision,7);
  assert.equal(stB.pageRevision,7);
  assert.equal(stB.pageKey,expectedKey('https://b.example/view?id=1#frag'));

  // Navigate tab-b cross-origin -> grant revoked, accessible becomes false
  tabBUrl='https://evil.other/leak';
  tabB.revision=8;
  const stBRevoked=await host.execute('tab.state',{runId:'r-state',tabId:'tab-b'});
  assert.equal(stBRevoked.accessible,false);
  assert.equal(stBRevoked.revision,8);
  assert.equal(stBRevoked.pageRevision,8);

  // Missing/closed tab
  const stClosed=await host.execute('tab.state',{runId:'r-state',tabId:'tab-gone'});
  assert.equal(stClosed.exists,false);
  assert.equal(stClosed.closed,true);
  assert.equal(stClosed.accessible,false);
  host.finish('r-state');
});

test('Phase 1: DesktopHost pins official Playwright MCP backend per run, enforces authorization/revocation/handoff, and never falls back to legacy',async()=>{
  const {browserExecutionError}=await import('../dist/desktop/browser-mcp-host.js');
  let tabAUrl='https://a.example/form';
  let tabBUrl='https://b.example/doc';
  const tabA={id:'tab-a',url:tabAUrl,revision:1,view:{webContents:{getURL:()=>tabAUrl,isDestroyed:()=>false}}};
  const tabB={id:'tab-b',url:tabBUrl,revision:2,view:{webContents:{getURL:()=>tabBUrl,isDestroyed:()=>false}}};
  const tabC={id:'tab-c',url:'https://c.example/private',revision:1,view:{webContents:{getURL:()=>'https://c.example/private',isDestroyed:()=>false}}};
  const tabs={
    items:[tabA,tabB,tabC],
    active:'tab-a',
    get:id=>{const t=tabs.items.find(item=>item.id===id);if(!t)throw new Error('目标标签已关闭');return t;},
    getCdpTargetId:async id=>`cdp-${id}`,
  };

  let legacyCalls=0;
  let providerCalls=0;
  const released=[];
  const invalidated=[];
  const provider={
    listTools:async()=>[{name:'browser_snapshot'},{name:'browser_click'}],
    call:async(target,name,args,signal,context)=>{
      providerCalls++;
      context?.verifyTarget?.();
      if(args.failUnknown){
        throw browserExecutionError('EXECUTION_DISCONNECTED_UNKNOWN','Playwright 断线，执行结果未知','unknown');
      }
      return {ok:true,backend:'playwright',target,name,args};
    },
    release:async runId=>{released.push(runId);},
    invalidateTab:tabId=>{invalidated.push(tabId);},
  };

  const host=new DesktopHost(tabs,()=>{},()=>{},()=>false);
  host.tools={run:async()=>{legacyCalls++;return {ok:true,backend:'legacy'};}};
  host.setBrowserProvider(provider);

  // 1. Unauthorized tab is rejected BEFORE Playwright provider is invoked
  host.register({runId:'r-pw-1',chatId:'c-pw-1',tabId:'tab-a',profileId:'profile-a'});
  await assert.rejects(
    host.execute('browser.run',{runId:'r-pw-1',name:'browser_snapshot',args:{tabId:'tab-c'}}),
    /未授权|只允许|共享/
  );
  assert.equal(providerCalls,0,'Unauthorized target must be rejected before calling Playwright');

  // 2. Authorization + navigation race inside lock: page navigates while awaiting user authorization -> rejected with STALE_PAGE_REVISION
  const pendingNavCall=host.execute('browser.run',{runId:'r-pw-1',name:'browser_click',args:{selector:'#submit'}});
  assert.ok(host.permission,'Authorization prompt should be created for web:https://a.example');
  tabA.revision=2;
  host.answer(host.permission.id,'once');
  await assert.rejects(pendingNavCall,err=>err.code==='STALE_PAGE_REVISION'&&err.executionStarted===false);
  assert.equal(providerCalls,0,'Stale revision after authorization must abort before Playwright executes');

  // 3. Authorized call succeeds with authoritative BrowserTarget (runId/profileId/tabId/pageRevision)
  const okCall=host.execute('browser.run',{runId:'r-pw-1',name:'browser_click',args:{selector:'#submit'}});
  assert.equal(host.permission?.scope,'browser-op:interact');
  host.answer(host.permission.id,'once');
  await new Promise(r=>setImmediate(r));
  assert.equal(host.permission?.scope,'web:https://a.example');
  host.answer(host.permission.id,'session');
  const res=await okCall;
  assert.equal(res.result.backend,'playwright');
  assert.deepEqual(res.result.target,{runId:'r-pw-1',profileId:'profile-a',tabId:'tab-a',pageRevision:2});
  assert.equal(legacyCalls,0);

  // 4. Execution failure/unknown NEVER retries or falls back to legacy
  const callsBefore=providerCalls;
  await assert.rejects(
    host.execute('browser.run',{runId:'r-pw-1',name:'browser_click',args:{selector:'#pay',failUnknown:true}}),
    err=>err.code==='EXECUTION_DISCONNECTED_UNKNOWN'&&err.executionStarted===true&&err.phase==='unknown'
  );
  assert.equal(providerCalls,callsBefore+1,'Must not blindly retry an unknown-outcome call');
  assert.equal(legacyCalls,0,'Must never fall back to legacy backend after Playwright starts');

  // 5. Call during user handoff/takeover is blocked with HANDOFF_PENDING
  await host.execute('run.handoff.pending',{runId:'r-pw-1',tabId:'tab-a'});
  const callsBeforeHandoff=providerCalls;
  await assert.rejects(
    host.execute('browser.run',{runId:'r-pw-1',name:'browser_click',args:{selector:'#submit'}}),
    err=>err.code==='HANDOFF_PENDING'
  );
  assert.equal(providerCalls,callsBeforeHandoff);

  // 6. Second concurrent chat runs on tab-b in parallel without interfering with r-pw-1
  host.register({runId:'r-pw-2',chatId:'c-pw-2',tabId:'tab-b',profileId:'profile-b'});
  const chat2Call=host.execute('browser.run',{runId:'r-pw-2',name:'browser_snapshot',args:{}});
  host.answer(host.permissionFor('tab-b','c-pw-2').id,'once');
  const res2=await chat2Call;
  assert.equal(res2.result.target.tabId,'tab-b');
  assert.equal(res2.result.target.profileId,'profile-b');

  // 7. Releasing runs calls provider.release(runId) without closing user tabs
  host.finish('r-pw-1');
  host.finish('r-pw-2');
  assert.ok(released.includes('r-pw-1')&&released.includes('r-pw-2'));
  assert.equal(tabs.items.length,3,'Releasing Playwright runs must preserve all user tabs');
  host.forget('tab-a');
  assert.ok(invalidated.includes('tab-a'));
});

test('browser_evaluate files injects controlled File wrapper for local files and pre-resolved imageRef and rejects relative paths',async()=>{
  const dir=await mkdtemp(path.join(tmpdir(),'dv-eval-files-'));
  try{
    const imgPath=path.join(dir,'badge.png');
    const pngBytes=Buffer.concat([Buffer.from([0x89,0x50,0x4e,0x47,0x0d,0x0a,0x1a,0x0a]),Buffer.from('badge-payload')]);
    await writeFile(imgPath,pngBytes);

    let capturedEvalArgs=null;
    const tab={id:'tab-eval',url:'https://designer.example/app',title:'Designer',revision:1,view:{webContents:{getURL:()=>'https://designer.example/app',getTitle:()=>'Designer',isDestroyed:()=>false}}};
    const tabs={items:[tab],get:id=>id==='tab-eval'?tab:null};
    const host=new DesktopHost(tabs,()=>{},()=>{},()=>true,undefined,undefined,()=>true);
    host.setBrowserProvider({
      listTools:async()=>[{name:'browser_evaluate',inputSchema:{type:'object',properties:{}}}],
      hasTool:async name=>name==='browser_evaluate',
      getRunOutputDir:()=>dir,
      call:async(_t,name,callArgs)=>{
        if(name==='browser_evaluate')capturedEvalArgs=callArgs;
        return {source:'official_playwright_mcp',tool:name,content:[{type:'text',text:'### Result\n{"ok":true}'}]};
      },
      release:async()=>{},
    });
    host.register({runId:'r-ef',chatId:'c-ef',tabId:'tab-eval',profileId:'p-ef'});

    // 1. Pre-resolved imageRef (dataBase64) wraps function cleanly without extra local-file critical prompt
    await host.execute('browser.run',{
      runId:'r-ef',
      name:'browser_evaluate',
      args:{
        function:'async (files) => files.medal.name',
        files:[{key:'medal',filename:'medal1.png',mimeType:'image/png',dataBase64:pngBytes.toString('base64')}],
      },
    });
    assert.ok(capturedEvalArgs&&!('files' in capturedEvalArgs),'files field must be stripped before upstream Playwright MCP');
    assert.match(capturedEvalArgs.function,/new File\(\[__bytes\], __item\.filename/);
    assert.match(capturedEvalArgs.function,/medal1\.png/);

    // 2. Local file path triggers critical authorization and injects File bytes
    const localCall=host.execute('browser.run',{
      runId:'r-ef',
      name:'browser_evaluate',
      args:{
        function:'async (files) => files.bg.size',
        files:[{key:'bg',source:{type:'file',path:imgPath}}],
      },
    });
    let pending=null;
    for(let i=0;i<50&&!pending;i++){
      pending=host.permissionFor('tab-eval','c-ef');
      if(!pending)await new Promise(r=>setTimeout(r,10));
    }
    assert.ok(pending,'Expected critical permission prompt for local file injection');
    assert.equal(pending.critical,true,'Local file injection must require critical confirmation');
    host.answer(pending.id,'once');
    await localCall;
    assert.match(capturedEvalArgs.function,/badge\.png/);

    // 3. Relative path is rejected before execution
    await assert.rejects(
      host.execute('browser.run',{
        runId:'r-ef',
        name:'browser_evaluate',
        args:{
          function:'async (files) => files.bad.size',
          files:[{key:'bad',source:{type:'file',path:'relative/secret.png'}}],
        },
      }),
      err=>err.code==='INVALID_UPLOAD_PATH'
    );
    host.finish('r-ef');
  }finally{
    await rm(dir,{recursive:true,force:true});
  }
});

test('toolResult.read and resource.read resolve not-found across namespaces while preserving permission, deleted, and version errors',async()=>{
  const dir=await mkdtemp(path.join(tmpdir(),'dv-res-compat-'));
  try{
    const toolResults=new ToolResults(path.join(dir,'tool-results'));
    const resources=new ResourceService(path.join(dir,'blobs'),undefined,{toolResults});
    const host=new DesktopHost(tabs(),()=>{},()=>{},()=>false,undefined,undefined,()=>false,undefined,toolResults,undefined,undefined,resources);
    host.register({runId:'r-a',chatId:'chat-a',tabId:'t',profileId:'prof-a'});

    // 1. Register a resource in chat-a and read it via toolResult.read(ref=resourceId)
    const reg=await resources.register(
      {profileId:'prof-a',chatId:'chat-a',runId:'r-a'},
      {provider:'playwright_output',name:'dv-scene.json',mimeType:'application/json; charset=utf-8',content:'{"components":["p1","p2"]}'},
    );
    const viaToolRead=await host.execute('toolResult.read',{runId:'r-a',ref:reg.resourceId,limit:2000});
    assert.equal(viaToolRead.content,'{"components":["p1","p2"]}');
    assert.equal('note' in viaToolRead,false,'No prompt-style note should be injected');

    // 2. Save a toolResult in chat-a and read it via resource.read(resourceId=resultRef)
    const saved=await toolResults.save('chat-a','mcp_figma','{"frame":"RISE"}');
    const viaResRead=await host.execute('resource.read',{runId:'r-a',resourceId:saved.ref,limit:2000});
    assert.equal(viaResRead.text,'{"frame":"RISE"}');

    // 3. Explicit wrong version does NOT fall back to toolResults
    await assert.rejects(
      host.execute('resource.read',{runId:'r-a',resourceId:reg.resourceId,version:99}),
      /资源或指定版本不存在/,
    );

    // 4. Deleted resource error is preserved and never swallowed
    const regDel=await resources.register(
      {profileId:'prof-a',chatId:'chat-a',runId:'r-a'},
      {provider:'playwright_output',name:'deleted.json',mimeType:'application/json; charset=utf-8',content:'{"x":1}'},
    );
    resources.memory.call('resourceMarkDeleted',{resourceId:regDel.resourceId});
    await assert.rejects(
      host.execute('toolResult.read',{runId:'r-a',ref:regDel.resourceId,limit:2000}),
      /资源已删除/,
    );
    host.finish('r-a');

    // 5. Cross-profile/chat permission error is NEVER swallowed
    host.register({runId:'r-b',chatId:'chat-b',tabId:'t',profileId:'prof-b'});
    await assert.rejects(
      host.execute('toolResult.read',{runId:'r-b',ref:reg.resourceId,limit:2000}),
      /无权访问其他身份或会话的资源/,
    );
    host.finish('r-b');
  }finally{
    await rm(dir,{recursive:true,force:true});
  }
});

test('browser_evaluate accepts up to 16 injected files and rejects 17; screenshot strips Ran Playwright code',async()=>{
  const {normalizePlaywrightMcpOutput}=await import('../dist/desktop/browser-mcp-host.js');
  const norm=normalizePlaywrightMcpOutput('browser_take_screenshot',[
    {
      type:'text',
      text:'### Result\n- [Screenshot of viewport](data\\playwright-mcp-output\\r1\\shot.png)\n### Ran Playwright code\n```js\nawait page.screenshot();\n```',
    },
  ],undefined);
  assert.deepEqual(norm.playwrightOutputs,['data\\playwright-mcp-output\\r1\\shot.png']);
  assert.equal(norm.content[0].text.includes('Ran Playwright code'),false);
  assert.equal(norm.content[0].text.includes('shot.png'),true);

  const dir=await mkdtemp(path.join(tmpdir(),'dv-eval16-'));
  try{
    const runOutputDir=path.join(dir,'run-out');
    await mkdir(runOutputDir,{recursive:true});
    const pngBytes=Buffer.from([0x89,0x50,0x4e,0x47,0x0d,0x0a,0x1a,0x0a]);
    const files12=[];
    for(let i=1;i<=12;i++){
      const p=path.join(runOutputDir,`icon-${i}.png`);
      await writeFile(p,pngBytes);
      files12.push({key:`k${i}`,source:{type:'file',path:p}});
    }
    let receivedFn='';
    const tab={id:'t',url:'https://example.test/app',title:'App',revision:1,view:{webContents:{getURL:()=>'https://example.test/app',getTitle:()=>'App',isDestroyed:()=>false}}};
    const mockTabs={items:[tab],get:id=>id==='t'?tab:null};
    let host;
    host=new DesktopHost(mockTabs,()=>{queueMicrotask(()=>{const p=host.permissionFor('t','c-16');if(p)host.answer(p.id,'once');});},()=>{},()=>true,undefined,undefined,()=>true);
    host.setBrowserProvider({
      listTools:async()=>[{name:'browser_evaluate',description:'eval',inputSchema:{type:'object'}}],
      hasTool:async name=>name==='browser_evaluate',
      getRunOutputDir:()=>runOutputDir,
      call:async(_target,name,args)=>{receivedFn=String(args.function||'');return {source:'official_playwright_mcp',tool:name,content:[{type:'text',text:'### Result\n{"ok":true}'}]};},
      release:async()=>{},
    });
    host.register({runId:'r-16',chatId:'c-16',tabId:'t',profileId:'p-16'});
    const res12=await host.execute('browser.run',{
      runId:'r-16',
      name:'browser_evaluate',
      args:{function:'async (files) => Object.keys(files).length',files:files12},
    });
    assert.equal(res12.result.source,'official_playwright_mcp');
    assert.equal(receivedFn.includes('"k12"'),true);

    const files17=Array.from({length:17},(_,idx)=>({key:`f${idx+1}`,dataBase64:pngBytes.toString('base64'),mimeType:'image/png'}));
    await assert.rejects(
      host.execute('browser.run',{
        runId:'r-16',
        name:'browser_evaluate',
        args:{function:'async (files) => files',files:files17},
      }),
      err=>err.code==='INVALID_ARGUMENT'&&String(err.message).includes('16'),
    );
    host.finish('r-16');
  }finally{
    await rm(dir,{recursive:true,force:true});
  }
});
