import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {DesktopHost} from '../dist/desktop/host.js';
import {ToolResults} from '../dist/desktop/tool-results.js';
import {address} from '../dist/desktop/tabs.js';
import {bounded} from '../dist/desktop/control.js';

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
test('browser_tabs keeps all tab metadata while excluding large UI favicons',async()=>{
  const metadata=[
    {id:'t',title:'Dashboard',url:'https://example.test',error:'',loading:false,back:true,forward:false},
    {id:'second',title:'Design',url:'https://example.test/design',error:'',loading:true,back:false,forward:false}
  ];
  const state=metadata.map(tab=>({...tab,favicon:'data:image/png;base64,'+'A'.repeat(40000)}));
  const host=new DesktopHost({...tabs(),state:()=>state},()=>{},()=>{},()=>false);
  host.register({runId:'tabs-run',chatId:'c',tabId:'t'});
  const response=await host.execute('browser.run',{runId:'tabs-run',name:'browser_tabs',args:{}});
  assert.deepEqual(JSON.parse(JSON.stringify(response).slice(0,30000)),{tabId:'t',result:metadata});
  assert.equal(state.filter(tab=>tab.favicon).length,2);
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
  const authorize=()=>host.execute('mcp.effect.prepare',{...tool,input:{url:'https://www.figma.com/design/ABC123/Frame?node-id=12-34'}});
  const save=ticket=>host.execute('mcp.effect.complete',{...tool,ticket,result:{structuredContent:{
    downloadUrl:'https://assets.example.test/signed',filename:'figma-ABC123-12-34.png'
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
  assert.equal(await save(ticket),true);
  await assert.rejects(save(ticket),/尚未授权/);
  assert.equal(saves,1);
  host.revokeMcp('builtin-figma');
  const nextRead=read();assert.ok(host.permission);host.answer(host.permission.id,'once');await nextRead;
  const nextDownload=authorize();assert.ok(host.permission);host.answer(host.permission.id,'deny');await assert.rejects(nextDownload,/拒绝/);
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
test('cross-origin redirect during browser_navigate requires re-authorization',async()=>{
  const tab={id:'t',url:'https://start.test/page',revision:1,view:{webContents:{getURL:()=>tab.url}}};
  const mockTabs={
    get:()=>tab,
    navigate:async()=>{tab.url='https://redirected.test/secret';}
  };
  const scopes=[];
  const host=new DesktopHost(mockTabs,()=>{
    if(host.permission){scopes.push(host.permission.scope);host.answer(host.permission.id,'once');}
  },()=>{},()=>false);
  host.register({runId:'r',chatId:'c',tabId:'t'});
  const res=await host.execute('browser.run',{runId:'r',name:'browser_navigate',args:{url:'https://start.test/page'}});
  assert.deepEqual(scopes,['web:https://start.test','web:https://redirected.test']);
  assert.equal(res.result.url,'https://redirected.test/secret');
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

function searchFixture({landingURL,loadError}={}){
  const pages=new Map([['original','https://example.test/']]);
  const navigations=[];
  const host=new DesktopHost({
    get(id){
      assert.ok(pages.has(id));
      return {id,view:{webContents:{getURL:()=>pages.get(id)}}};
    },
    create(){pages.set('results','');return 'results';},
    async navigate(id,url){
      navigations.push(url);
      if(loadError)throw loadError;
      pages.set(id,landingURL??url);
    },
  },()=>{},()=>{},()=>false);
  host.register({runId:'search-run',chatId:'chat',tabId:'original'});
  const search=args=>host.execute('browser.run',{runId:'search-run',name:'browser_search',args});
  return {host,pages,navigations,search};
}

test('browser_search encodes keywords, opens a new tab only after approval and binds the result',async()=>{
  const {host,pages,navigations,search}=searchFixture();
  const query='电子 文档 & API';
  const href='https://www.bing.com/search?q=%E7%94%B5%E5%AD%90%20%E6%96%87%E6%A1%A3%20%26%20API';
  assert.equal(address(query),href);
  const pending=search({query:` ${query} `});
  assert.equal(host.permission.scope,'web:https://www.bing.com');
  assert.ok(host.permission.detail.includes(query));
  assert.deepEqual([...pages.keys()],['original']);
  assert.deepEqual(navigations,[]);
  host.answer(host.permission.id,'session');
  assert.deepEqual(await pending,{result:{tabId:'results',url:href},tabId:'results'});
  assert.equal(pages.get('original'),'https://example.test/');

  const urlQuery='https://example.test/?a=1&b=2';
  const result=await search({query:urlQuery});
  assert.equal(new URL(result.result.url).origin,'https://www.bing.com');
  assert.equal(new URL(result.result.url).searchParams.get('q'),urlQuery);
});

test('browser_search leaves the original tab on invalid input, denial or cancellation before navigation',async()=>{
  const {host,pages,navigations,search}=searchFixture();
  for(const args of [{},{query:42},{query:'  '}])await assert.rejects(search(args),/请输入搜索词/);
  assert.equal(host.permission,undefined);
  const denied=search({query:'Electron'});
  host.answer(host.permission.id,'deny');
  await assert.rejects(denied,/拒绝/);
  const cancelled=search({query:'Electron'});
  host.cancel('search-run');
  await assert.rejects(cancelled);
  assert.equal(host.permission,undefined);
  assert.equal(host.active.target.tabId,'original');
  assert.deepEqual([...pages.keys()],['original']);
  assert.deepEqual(navigations,[]);
});

test('browser_search binds the redirected result only after the destination is authorized',async()=>{
  const landingURL='https://redirected.test/results';
  for(const choice of ['deny','once']){
    const {host,search}=searchFixture({landingURL});
    const pending=search({query:'Electron'});
    host.answer(host.permission.id,'once');
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(host.permission.scope,'web:https://redirected.test');
    assert.equal(host.active.target.tabId,'original');
    host.answer(host.permission.id,choice);
    if(choice==='deny'){
      await assert.rejects(pending,/拒绝/);
      assert.equal(host.active.target.tabId,'original');
    }else{
      assert.deepEqual(await pending,{result:{tabId:'results',url:landingURL},tabId:'results'});
    }
  }
});

test('browser_search keeps the original target when the results fail to load',async()=>{
  const loadError=new Error('页面加载失败');
  for(const options of [{loadError},{landingURL:''}]){
    const {host,search}=searchFixture(options);
    const pending=search({query:'Electron'});
    host.answer(host.permission.id,'once');
    await assert.rejects(pending,/页面加载失败|搜索结果页未加载/);
    assert.equal(host.active.target.tabId,'original');
  }
});

test('browser_eval executes JavaScript in main world with origin authorization and validation',async()=>{
  const calls=[];
  const tab={id:'t',revision:1,view:{webContents:{
    getURL:()=> 'https://designer.test/app',
    executeJavaScript:async(code,userGesture)=>{
      calls.push({code,userGesture});
      if(code.includes('throwBoom'))return {ok:false,error:'boom'};
      return {ok:true,value:{sdk:'__DVSDK__',count:2}};
    },
  }}};
  const host=new DesktopHost({get:()=>tab},()=>{},()=>{},()=>false);
  host.register({runId:'eval-run',chatId:'c',tabId:'t'});

  for(const bad of [{},{script:''},{script:'   '},{script:'a'.repeat(20001)}]){
    await assert.rejects(host.execute('browser.run',{runId:'eval-run',name:'browser_eval',args:bad}),/JavaScript/);
    assert.equal(host.permission,undefined);
  }

  const exprPending=host.execute('browser.run',{runId:'eval-run',name:'browser_eval',args:{script:'window.__DVSDK__.getState()'}});
  assert.equal(host.permission.scope,'web:https://designer.test');
  assert.match(host.permission.detail,/browser_eval/);
  host.answer(host.permission.id,'once');
  assert.deepEqual(await exprPending,{tabId:'t',result:{value:{sdk:'__DVSDK__',count:2}}});
  assert.equal(calls[0].userGesture,true);
  assert.match(calls[0].code,/return \(window\.__DVSDK__\.getState\(\)\);/);

  const stmtPending=host.execute('browser.run',{runId:'eval-run',name:'browser_eval',args:{script:'console.log(1); return 42;'}});
  host.answer(host.permission.id,'once');
  await stmtPending;
  assert.doesNotMatch(calls[1].code,/return \(console\.log/);

  const iifePending=host.execute('browser.run',{runId:'eval-run',name:'browser_eval',args:{script:'(() => { return 42; })()'}});
  host.answer(host.permission.id,'once');
  await iifePending;
  assert.match(calls[2].code,/return \(\(\(\) => \{ return 42; \}\)\(\)\);/);

  const errPending=host.execute('browser.run',{runId:'eval-run',name:'browser_eval',args:{script:'throwBoom()'}});
  host.answer(host.permission.id,'once');
  await assert.rejects(errPending,/boom/);

  const callCountBeforeSyntax=calls.length;
  const syntaxPending=host.execute('browser.run',{runId:'eval-run',name:'browser_eval',args:{script:'const x = (; return x;'}});
  host.answer(host.permission.id,'once');
  await assert.rejects(syntaxPending,/SyntaxError/);
  assert.equal(calls.length,callCountBeforeSyntax);

  const stalePending=host.execute('browser.run',{runId:'eval-run',name:'browser_eval',args:{script:'1+1'}});
  tab.revision=2;
  host.answer(host.permission.id,'once');
  await assert.rejects(stalePending,/页面已变化/);
});

test('full_access skips authorization prompts and grantPending resolves an active prompt',async()=>{
  let fullAccess=false;
  const tab={id:'t',url:'https://designer.test/',revision:1,view:{webContents:{
    getURL:()=>tab.url,
    isDestroyed:()=>false,
    executeJavaScript:async()=>({ok:true,value:42}),
  }}};
  const host=new DesktopHost({get:()=>tab},()=>{},()=>{},()=>true,undefined,undefined,()=>fullAccess);
  host.register({runId:'fa-run',chatId:'c',tabId:'t'});

  const pending=host.execute('authorization.request',{runId:'fa-run',scope:'mcp:figma',detail:'figma_outline'});
  assert.equal(host.permission.scope,'mcp:figma');
  fullAccess=true;
  host.grantPending();
  assert.equal(await pending,true);
  assert.equal(host.permission,undefined);

  assert.equal(await host.execute('authorization.request',{runId:'fa-run',scope:'mcp:other',detail:'tool'}),true);
  assert.equal(host.permission,undefined);
  assert.deepEqual(await host.execute('browser.run',{runId:'fa-run',name:'browser_eval',args:{script:'1+1'}}),{tabId:'t',result:{value:42}});
  assert.equal(host.permission,undefined);

  fullAccess=false;
  const promptAgain=host.execute('authorization.request',{runId:'fa-run',scope:'mcp:another',detail:'tool'});
  assert.equal(host.permission.scope,'mcp:another');
  host.answer(host.permission.id,'deny');
  await assert.rejects(promptAgain,/用户拒绝/);
});

test('host offloads large tool results, supports slicing/querying and isolates across conversations',async t=>{
  const dir=await mkdtemp(path.join(tmpdir(),'dv-tool-results-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const store=new ToolResults(dir);
  const host=new DesktopHost(tabs(),()=>{},()=>{},()=>false,undefined,undefined,()=>true,undefined,undefined,store);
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
  const pending=host.execute('browser.run',{runId:'run-1',name:'browser_open',args:{url:'https://bg.example/'}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(host.permissionFor('tab-1','chat-1')?.runId,'run-1');
  assert.equal(host.permissionFor('tab-2','chat-2'),undefined);
  assert.equal(host.permissionFor('tab-2'),undefined);
  host.answer(host.permission.id,'once');
  const res=await pending;
  assert.equal(res.tabId,'bg-tab');
  assert.deepEqual(createCalls,[{url:'',options:{activate:false}}]);
  assert.equal(host.permissionFor('tab-1','chat-1'),undefined);
  host.finish('run-1');
});
