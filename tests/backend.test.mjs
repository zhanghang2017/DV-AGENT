import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,rm,writeFile,readFile,mkdir} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {createServer} from 'node:http';
import {spawn} from 'node:child_process';
import {Readable} from 'node:stream';
import {Repository} from '../dist/desktop/repository.js';
import {DesktopApplication} from '../dist/desktop/application.js';
import {BackendBridge} from '../dist/desktop/backend.js';
import {ArtifactsStore} from '../dist/desktop/artifacts.js';
import {DesktopHost} from '../dist/desktop/host.js';
import {DownloadManager} from '../dist/desktop/downloads.js';
import {buildUnifiedBrowserCatalog} from '../dist/desktop/browser-tools.js';
import electron from 'electron';
import {createHash} from 'node:crypto';
import {DatabaseSync} from 'node:sqlite';
import {filesystemRuntime,initializeFilesystem,FILESYSTEM_ID} from '../dist/desktop/filesystem.js';
import {packageRuntime,initializePackageServices} from '../dist/desktop/builtin-packages.js';
import {figmaPackage} from '../dist/defaults/skills/figma/registration.js';

const FIGMA_ID=figmaPackage.id;
function storedCredential(directory,key){const db=new DatabaseSync(path.join(directory,'dv-agent.sqlite'));try{return JSON.parse(db.prepare('SELECT body FROM credentials WHERE key=?').get(key).body);}finally{db.close();}}

const wait=async(fn,label='Backend operation')=>{const deadline=Date.now()+20_000;while(Date.now()<deadline){if(await fn())return;await new Promise(resolve=>setTimeout(resolve,50));}throw new Error(label+' timed out');};
const sse=(res,delta)=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta}]})+'\r\n\r\ndata: [DONE]\r\n\r\n');};
const toolResult=message=>JSON.parse(message.content.replace(/^<untrusted_page_content[^>]*>\n([\s\S]*)\n<\/untrusted_page_content>$/,'$1'));
const toolCall=(id,name,args)=>({tool_calls:[{index:0,id,function:{name,arguments:JSON.stringify(args)}}]});
async function http(t,handler){const server=createServer(handler);await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));t.after(()=>{server.closeAllConnections();server.close();});return 'http://127.0.0.1:'+server.address().port;}
async function kernelHttp(t,handler){
  return http(t,async(req,res)=>{
    let body='';for await(const chunk of req)body+=chunk;
    const data=JSON.parse(body);
    data.messages=data.messages.filter(m=>m.role!=='user'||!String(m.content).startsWith('['));
    return handler(Object.assign(Readable.from([JSON.stringify(data)]),{headers:req.headers,url:req.url}),res);
  });
}
const officialTestTools=buildUnifiedBrowserCatalog([
  {name:'browser_navigate',description:'Navigate to a URL',inputSchema:{type:'object',properties:{url:{type:'string'}},required:['url']}},
  {name:'browser_snapshot',description:'Page snapshot',inputSchema:{type:'object',properties:{}}},
  {name:'browser_click',description:'Click',inputSchema:{type:'object',properties:{target:{type:'string'}},required:['target']}},
  {name:'browser_take_screenshot',description:'Take a screenshot',inputSchema:{type:'object',properties:{scale:{type:'string'}},required:['scale']}},
  {name:'browser_evaluate',description:'Evaluate JavaScript',inputSchema:{type:'object',properties:{function:{type:'string'}},required:['function']}},
  {name:'browser_tabs',description:'Manage tabs',inputSchema:{type:'object',properties:{action:{type:'string'}},required:['action']}},
]);
async function fixture(t,options={},prepareRuntime,downloads){
  const directory=await mkdtemp(path.join(tmpdir(),'dv-python-test-'));
  let mutations=0;
  const tabs={active:'first',get(id='first'){assert.equal(id,'first');return {id:'first',revision:1,view:{webContents:{getURL:()=> 'https://example.test/',executeJavaScriptInIsolatedWorld:async()=>{mutations++;return true;}}}};}};
  let bridge;
  const host=new DesktopHost(tabs,()=>{},(runId,waiting)=>{if(bridge.status==='ready')void bridge.request('run.permission',{runId,waiting}).catch(()=>{});},id=>repository.publicSettings().mcp.some(c=>c.id===id&&c.enabled),downloads,undefined,undefined,undefined,undefined,new ArtifactsStore(path.join(directory, 'artifacts')));
  host.setBrowserProvider({
    listTools:async()=>[],
    call:async(target,name,args)=>{
      if(name==='browser_click'){mutations++;return {source:'official_playwright_mcp',tool:name,tabId:target.tabId,executionState:'completed',content:[{type:'text',text:'clicked'}]};}
      if(name==='browser_navigate'){
        if(typeof tabs.navigate==='function'){
          const tabId=tabs.create?tabs.create():target.tabId;
          await tabs.navigate(tabId,args.url);
          return {source:'official_playwright_mcp',tool:name,tabId,url:args.url,executionState:'completed',content:[{type:'text',text:`navigated ${args.url}`}]};
        }
        return {source:'official_playwright_mcp',tool:name,tabId:target.tabId,url:args.url,executionState:'completed',content:[{type:'text',text:`navigated ${args.url}`}]};
      }
      if(name==='browser_snapshot'){
        const tab=tabs.get(target.tabId);
        const url=tab?.view?.webContents?.getURL?.()||tab?.url||'https://example.test/';
        return {source:'official_playwright_mcp',tool:name,tabId:target.tabId,url,text:'Electron 官方文档',executionState:'completed',content:[{type:'text',text:'Electron 官方文档'}]};
      }
      return {source:'official_playwright_mcp',tool:name,tabId:target.tabId,executionState:'completed',content:[{type:'text',text:'ok'}]};
    },
    release:async()=>{},
    invalidateTab:()=>{},
  });
  const hostCall=async(method,args)=>{
    if(method==='secret.encrypt')return Buffer.from('fixture:'+args.value).toString('base64');
    if(method==='secret.decrypt'){const value=Buffer.from(args.value,'base64').toString();if(!value.startsWith('fixture:'))throw new Error('Invalid test cipher');return value.slice(8);}
    const result=await host.execute(method,args);if(method==='run.end')await bridge.host(method,args);return result;
  };
  const repository=new Repository(directory,{encrypt:value=>hostCall('secret.encrypt',{value}),decrypt:value=>hostCall('secret.decrypt',{value})},prepareRuntime);await repository.load();
  let transport;
  transport=new BackendBridge({root:process.cwd(),profile:directory,packaged:false,resources:'',tools:officialTestTools,
    config:()=>repository.runtimeConfig(),host:(method,args)=>method.startsWith('credential.')||method==='run.checkpoint'?bridge.host(method,args):hostCall(method,args),
    event:event=>{void bridge.event(event);},changed:()=>{if(transport.status==='failed'){host.reset();void bridge.interrupted();}},
    ...(process.env.DV_AGENT_BACKEND_EXE?{command:[process.env.DV_AGENT_BACKEND_EXE]}:{}),...options});
  bridge=new DesktopApplication(repository,transport,()=>{},()=>host.reset(),id=>host.revokeMcp(id));
  t.after(async()=>{await bridge.stop();await repository.close();await rm(directory,{recursive:true,force:true,maxRetries:20,retryDelay:100});});
  await bridge.start();
  return {bridge,host,tabs,directory,repository,transport,mutations:()=>mutations};
}
async function inspect(bridge){const state=await bridge.snapshot();return {...state,runs:(await bridge.repository.listRuns()).items,chats:await Promise.all((await bridge.repository.listChats()).items.map(c=>bridge.repository.chat(c.id)))};}
async function configure(bridge,base,key='fixture-key'){
  const modelId=await bridge.request('model.save',{value:{name:'Test',baseURL:base,model:'fixture',key}});
  const chatId=await bridge.request('chat.new');return {modelId,chatId};
}

test('a cold RPC backend generates and reads a scoped workbook',async t=>{
  const f=await fixture(t);
  const base=await kernelHttp(t,async(req,res)=>{
    let raw='';
    for await(const chunk of req)raw+=chunk;
    const data=JSON.parse(raw);
    const replies=data.messages.filter(message=>message.role==='tool');
    if(!data.tools?.length||replies.some(message=>message.tool_call_id==='read-sheet')){
      return sse(res,{content:'已完成核验。'});
    }
    if(replies.some(message=>message.tool_call_id==='write-sheet')){
      return sse(res,toolCall('read-sheet','doc_read',{artifactName:'report.xlsx',sheet:'KPI',maxRows:20}));
    }
    if(!data.tools.some(tool=>tool.function.name==='doc_write')){
      return sse(res,toolCall('locate','tool_search',{names:['doc_write']}));
    }
    return sse(res,toolCall('write-sheet','doc_write',{name:'report.xlsx',content:{sheets:[{name:'KPI',rows:[['indicator','value'],['total',42]]}]}}));
  });
  const ids=await configure(f.bridge,base);
  await f.bridge.request('chat.send',{...ids,text:'生成 report.xlsx 并核验 KPI 工作表。',tabId:'first'});
  await wait(()=>!f.bridge.busy,'Cold workbook round trip');
  const chat=await f.repository.chat(ids.chatId);
  const trace=chat.traces.find(entry=>entry.id==='read-sheet');
  assert.ok(trace,JSON.stringify(chat.traces.map(({name,detail})=>[name,detail.slice(0,160)])));
  assert.equal(trace.invocationStatus,'succeeded',trace.detail);
  assert.deepEqual(JSON.parse(trace.detail).rows,[['indicator','value'],['total','42']]);
});

test('Python invokes bundled Filesystem only after permission and saves a browser report',async t=>{
  const f=await fixture(t,{},config=>filesystemRuntime(config,electron,path.resolve('dist/mcp/filesystem')));
  await initializeFilesystem(f.repository);
  await f.bridge.request('mcp.toggle',{id:FILESYSTEM_ID,enabled:true});
  await wait(async()=>f.transport.state.mcp.find(s=>s.id===FILESYSTEM_ID)?.status==='已连接');
  const config=f.repository.publicSettings().mcp.find(s=>s.id===FILESYSTEM_ID),report=path.join(config.directory,'report.md');
  const tools=f.transport.state.mcp.find(s=>s.id===FILESYSTEM_ID).tools;
  const alias='mcp_'+createHash('sha256').update(FILESYSTEM_ID).digest('hex').slice(0,12)+'_'+tools.findIndex(t=>t.name==='write_file');
  const base=await kernelHttp(t,async(req,res)=>{
    let raw='';for await(const c of req)raw+=c;const data=JSON.parse(raw);
    const user=data.messages.findLastIndex(message=>message.role==='user');
    const results=data.messages.slice(user+1).filter(message=>message.role==='tool');
    const saved=results.find(message=>message.tool_call_id==='save');
    if(saved)return sse(res,{content:toolResult(saved).error?'报告未保存，权限被拒绝':'报告已保存'});
    if(!data.tools?.length)return sse(res,{content:'报告操作已结束'});
    if(!results.length)sse(res,toolCall('read','browser_read',{}));
    else if(!data.tools.some(t=>t.function.name===alias))sse(res,toolCall('locate-write','tool_search',{names:[alias]}));
    else{
      assert.ok(data.tools.some(t=>t.function.name===alias));
      sse(res,toolCall('save',alias,{path:report,content:'# Browser report\nSaved from browser context.'}));
    }
  });
  const ids=await configure(f.bridge,base);
  await f.bridge.request('chat.send',{...ids,text:'Read this page and save a report',tabId:'first'});
  await wait(()=>f.host.permission);
  await assert.rejects(readFile(report));
  await assert.rejects(f.bridge.request('mcp.toggle',{id:FILESYSTEM_ID,enabled:false}),/停止/);
  f.host.answer(f.host.permission.id,'deny');
  await wait(()=>!f.bridge.busy);
  assert.ok((await f.repository.chat(ids.chatId)).traces.some(trace=>
    trace.name===alias&&trace.invocationStatus!=='succeeded'));
  await assert.rejects(readFile(report));
  const approvedChat=await f.bridge.request('chat.new');
  const {runId:approvedRun}=await f.bridge.request('chat.send',{...ids,chatId:approvedChat,text:'Read and save again',tabId:'first'});
  await wait(()=>f.host.permission);f.host.answer(f.host.permission.id,'session');
  await wait(()=>!f.bridge.busy);
  assert.equal((await f.repository.run(approvedRun)).status,'succeeded');
  assert.match(await readFile(report,'utf8'),/Browser report/);
  await f.bridge.request('mcp.toggle',{id:FILESYSTEM_ID,enabled:false});
  assert.equal(f.transport.state.mcp.find(s=>s.id===FILESYSTEM_ID).status,'未连接');
});

test('bundled Figma reads and downloads with a private token, reconnects on rotation and stops on clear',async t=>{
  let preload,downloadsDir,downloads;
  const signed='https://assets.example.test/export.png?signature=private-fixture';
  const png=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAABklEQVR4nGNgSDnFkIK1AAAAB0lEQVTxHwADwAIs+ittyAAAAABJRU5ErkJggg==','base64');
  const bundle=path.resolve('dist/defaults/skills');
  const f=await fixture(t,{},config=>{
    const runtime=packageRuntime(config,electron,bundle);
    const figma=runtime.mcp.find(server=>server.id===FIGMA_ID);
    if(figma)figma.args.unshift('--import',preload);
    return runtime;
  },{
    directory:()=>downloadsDir,
    save:(url,filename,signal)=>downloads.savePng(url,filename,signal,async(asset,options)=>{
      assert.equal(asset.href,signed);
      assert.equal(options.headers,undefined);
      return new Response(png);
    }),
  });
  downloadsDir=path.join(f.directory,'downloads');
  downloads=new DownloadManager(()=>downloadsDir,()=>{},async()=>'',()=>{});
  const mock=path.join(f.directory,'figma-fixture.mjs');
  const exportAudit=path.join(f.directory,'export-audit.txt');
  preload=pathToFileURL(mock).href;
  const first='figma-fixture-first-private-token',second='figma-fixture-second-private-token';
  await writeFile(mock,`import {appendFileSync} from 'node:fs';
  globalThis.fetch=async(url,options)=>{
    const token=options.headers['X-Figma-Token'];
    const name=token===${JSON.stringify(first)}?'Fixture first':token===${JSON.stringify(second)}?'Fixture second':'';
    if(url.origin!=='https://api.figma.com'||!name)return new Response(null,{status:401});
    if(url.pathname==='/v1/images/ABC123'){
      appendFileSync(${JSON.stringify(exportAudit)},'export\\n');
      return Response.json({images:{'12:34':${JSON.stringify(signed)}}});
    }
    if(url.pathname==='/v1/files/PRIVATE/nodes')return new Response(null,{status:403});
    if(url.pathname==='/v1/files/ABC123')return Response.json({name,document:{children:[
      {name:'Overview',children:[{id:'12:34',name:'Dashboard',type:'FRAME'}]}
    ]}});
    if(url.pathname!=='/v1/files/ABC123/nodes')return new Response(null,{status:404});
    const nodeId=url.searchParams.get('ids');
    if(nodeId==='12:35'){
      const children=Array.from({length:url.searchParams.has('depth')?600:50},(_,index)=>({id:'31:'+index,name:index===0?'顶部导航':'Layer '+index,type:'TEXT',characters:'text '.repeat(60)}));
      return Response.json({name,nodes:{'12:35':{document:{id:'12:35',name:'Large',type:'FRAME',children}}}});
    }
    if(['12:36','12:37','12:38'].includes(nodeId)){
      const navigation=(id,name='顶部导航')=>({id,name,type:'FRAME',children:[]});
      const children=nodeId==='12:36'?[navigation('31:111')]:nodeId==='12:37'?[navigation('31:111'),navigation('31:112')]:[navigation('31:112','相似导航')];
      return Response.json({name,nodes:{[nodeId]:{document:{id:nodeId,name:'Dashboard',type:'FRAME',children}}}});
    }
    if(nodeId==='31:111')return Response.json({name,nodes:{[nodeId]:{document:{id:nodeId,name:'顶部导航',type:'FRAME',children:[]}}}});
    return Response.json({name,nodes:{'12:34':{document:{id:'12:34',name:'Dashboard',type:'FRAME',absoluteBoundingBox:{x:200,y:300,width:1920,height:1080}}}}});
  };`);
  await initializePackageServices(f.repository);
  await f.repository.editConfig(data=>{data.settings.mcp[0].name='Figma（只读）';});
  await initializePackageServices(f.repository);
  const initial=f.repository.publicSettings().mcp;
  assert.equal(initial[0].name,'Figma');
  assert.deepEqual(initial.map(server=>[server.id,server.enabled,server.hasSecrets]),[[FIGMA_ID,false,false]]);
  await assert.rejects(f.bridge.request('mcp.toggle',{id:FIGMA_ID,enabled:true}),/填写/);
  await assert.rejects(f.bridge.request('mcp.remove',{id:FIGMA_ID}),/停用/);
  await assert.rejects(f.bridge.request('mcp.save',{value:{id:FIGMA_ID,type:'stdio',name:'Override',command:'node'}}),/内置/);
  const save=token=>f.bridge.request('mcp.save',{value:{id:FIGMA_ID,type:'builtin',provider:'figma',token}});
  await save(first);
  const connection=await f.bridge.request('mcp.test',{id:FIGMA_ID});
  const toolNames=connection.tools.map(tool=>tool.name);
  assert.deepEqual(toolNames,['figma_list_frames','figma_outline','figma_render_preview','figma_read_frame','figma_download_image']);
  await f.bridge.request('mcp.toggle',{id:FIGMA_ID,enabled:true});
  await wait(()=>f.transport.state.mcp.find(server=>server.id===FIGMA_ID)?.status==='已连接');
  const readLimitKey=f.transport.state.mcp.find(server=>server.id===FIGMA_ID).tools.find(tool=>tool.name==='figma_read_frame').limitKey;
  const layoutLimitKey=f.transport.state.mcp.find(server=>server.id===FIGMA_ID).tools.find(tool=>tool.name==='figma_outline').limitKey;
  assert.match(readLimitKey,/^mcp:[a-f0-9]{64}$/);
  const prefix='mcp_'+createHash('sha256').update(FIGMA_ID).digest('hex').slice(0,12);
  const base=await kernelHttp(t,async(req,res)=>{
    let raw='';for await(const chunk of req)raw+=chunk;
    assert.ok(!raw.includes(first)&&!raw.includes(second)&&!raw.includes('private-fixture'));
    const data=JSON.parse(raw),start=data.messages.findLastIndex(message=>message.role==='user');
    const last=data.messages.slice(start+1).findLast(message=>message.role==='tool')??data.messages.at(-1);
    if(data.messages[0].content.includes('技能工作流助手')){
      assert.equal(data.tools,undefined);
      const toolMessages=data.messages.slice(start+1).filter(message=>message.role==='tool');
      const [skillMessage,...pages]=toolMessages.map(message=>JSON.parse(message.content));
      assert.match(skillMessage.text,/Figma 读稿/);
      if(data.messages[start].content.startsWith('/review '))assert.match(skillMessage.text,/本地读稿规则/);
      assert.ok(pages.length);
      if(pages[0].frames){
        assert.equal(pages[0].frames[0].url,'https://www.figma.com/design/ABC123?node-id=12%3A34');
      }else if(data.messages[start].content.endsWith('只读一页')){
        assert.equal(pages.length,1);
        assert.ok(pages[0].nextCursor);
        assert.match(data.messages[0].content,/工具调用上限/);
      }else if(pages[0].items&&pages.at(-1).nextCursor){
        assert.equal(pages.length,3);
        assert.match(data.messages[0].content,/只读取了部分内容/);
        if(data.messages[start].content.includes('顶部导航'))assert.match(data.messages[0].content,/无法确认目标唯一/);
      }else if(pages.at(-1).layers){
        assert.equal(pages.at(-1).frame.id,'31:111');
      }else if(/node-id=12-3[78]/.test(data.messages[start].content)){
        assert.match(data.messages[0].content,/多个同名节点|未找到该名称的节点/);
      }
      return sse(res,{content:'读稿完成',tool_calls:[{index:0,id:'no-fallback',function:{name:'browser_open',arguments:'{}'}}]});
    }
    const deniedExport=data.messages[start].content==='拒绝下载大屏画板';
    const download=deniedExport||data.messages[start].content==='下载大屏画板';
    const limited=data.messages[start].content==='验证 MCP 工具上限';
    const alias=prefix+'_'+toolNames.indexOf(download?'figma_download_image':'figma_read_frame');
    if(!data.tools?.length){
      assert.ok(deniedExport||limited);
      return sse(res,{content:deniedExport?'下载未获授权':'已限制为一次'});
    }
    if(last.role!=='tool'||last.tool_call_id==='find-figma'){
      if(!data.tools.some(tool=>tool.function.name===alias))return sse(res,toolCall('find-figma','tool_search',{names:[alias]}));
      assert.ok(data.tools.some(tool=>tool.function.name===alias));
      const figmaCall=index=>({index,id:`figma-${start}-${index}`,function:{name:alias,arguments:'{"url":"https://www.figma.com/design/ABC123/Dashboard?node-id=12-34"}'}});
      sse(res,{tool_calls:limited?[figmaCall(0),figmaCall(1)]:[figmaCall(0)]});
    }else if(limited){
      assert.ok(data.tools.every(tool=>tool.function.name!==alias));
      assert.match(JSON.parse(last.content).error,/1 次调用上限/);
      sse(res,{content:'已限制为一次'});
    }else if(download){
      const result=toolResult(last);
      if(deniedExport){
        assert.match(result.error,/拒绝/);
        return sse(res,{content:'下载未获授权'});
      }
      assert.deepEqual(result,{
        filename:'figma-ABC123-12-34.png',
        path:path.join(downloadsDir,'figma-ABC123-12-34.png'),
        origin:{provider:'figma',source:'figma',resourceId:'ABC123:12:34',uri:'https://www.figma.com/design/ABC123/Dashboard?node-id=12-34',fileKey:'ABC123',nodeId:'12:34',scale:1},
        transform:{scaleX:1,scaleY:1,offsetX:0,offsetY:0},
        purpose:'reference',
        isReference:true,
      });
      sse(res,{content:'已下载 PNG'});
    }else{
      const result=JSON.parse(toolResult(last).content[0].text);
      assert.equal(result.frame.bounds.width,1920);
      sse(res,{content:result.file});
    }
  });
  const ids=await configure(f.bridge,base);
  for(const [expected,choice] of [['Fixture first','session'],['Fixture second','once']]){
    if(choice==='once'){
      await save(second);
      await wait(()=>f.transport.state.mcp.find(server=>server.id===FIGMA_ID)?.status==='已连接');
    }
    await f.bridge.request('chat.send',{...ids,text:'读取大屏画板',tabId:'first'});
    await wait(()=>f.host.permission);
    assert.equal(f.host.permission.scope,'mcp-tool:'+JSON.stringify([FIGMA_ID,'figma_read_frame']));
    f.host.answer(f.host.permission.id,choice);
    await wait(async()=>(await inspect(f.bridge)).runs[0]?.status==='succeeded');
    assert.equal((await f.repository.chat(ids.chatId)).messages.at(-1).content,expected);
    await wait(()=>!f.bridge.busy);
  }
  const file='https://www.figma.com/design/ABC123/Dashboard';
  const large=file+'?node-id=12-35';
  const runSkill=async({text,tabUrl,skillId,choice,expected})=>{
    const chatId=await f.bridge.request('chat.new');
    const {runId}=await f.bridge.request('chat.send',{...ids,chatId,text,tabId:'first',tabUrl,skillId});
    const answers=[].concat(choice??[]);let previousPermission;
    await wait(async()=>{
      if(f.host.permission&&f.host.permission.id!==previousPermission){
        assert.ok(answers.length,'unexpected authorization');
        assert.equal(JSON.parse(f.host.permission.scope.slice(9))[0],FIGMA_ID);
        previousPermission=f.host.permission.id;
        f.host.answer(previousPermission,answers.length>1?answers.shift():answers[0]);
      }
      return ['succeeded','failed'].includes((await f.bridge.request('run.get',{runId}))?.status);
    });
    await wait(()=>!f.bridge.busy);
    const {messages,traces}=await f.repository.chat(chatId);
    assert.match(messages.at(-1).content,expected);
    assert.equal(messages.at(-1).tool_calls,undefined);
    assert.ok(traces.every(trace=>['skill_read','figma_outline','figma_read_frame','figma_list_frames'].includes(trace.name)));
    return traces.filter(trace=>trace.name!=='skill_read');
  };
  const names=traces=>traces.map(trace=>trace.name);
  for(const input of [{text:large+' 帮我读取布局信息'},{text:'/figma '+large+' 帮我读取布局信息'},
    {text:large+' 帮我读取布局信息',skillId:FIGMA_ID},{text:'/figma',tabUrl:large}]){
    assert.deepEqual(names(await runSkill({...input,choice:'once',expected:/读稿完成/})),Array(3).fill('figma_outline'));
  }
  assert.deepEqual(names(await runSkill({text:'/figma '+file,choice:'once',expected:/读稿完成/})),['figma_list_frames']);
  const detailText=' 帮我读取顶部导航的样式';
  for(const entry of [{},{skillId:FIGMA_ID}]){
    assert.deepEqual(names(await runSkill({...entry,text:file+'?node-id=12-36'+detailText,choice:['once','once'],expected:/读稿完成/})),['figma_outline','figma_read_frame']);
  }
  for(const nodeId of ['12-37','12-38','12-35']){
    const traces=await runSkill({text:file+'?node-id='+nodeId+detailText,choice:'once',expected:/读稿完成/});
    assert.deepEqual(names(traces),Array(nodeId==='12-35'?3:1).fill('figma_outline'));
  }
  assert.deepEqual(names(await runSkill({text:file+'?node-id=31-111 读取这个模块的图层和样式',choice:'once',expected:/读稿完成/})),['figma_read_frame']);
  await f.bridge.request('tools.limit',{name:layoutLimitKey,limit:1});
  const limitedTraces=await runSkill({text:'读取 '+large+'，只读一页',choice:'once',expected:/读稿完成/});
  assert.deepEqual(names(limitedTraces),['figma_outline']);
  await f.bridge.request('tools.limit',{name:layoutLimitKey,limit:50});
  await f.bridge.request('tools.limit',{name:readLimitKey,limit:1});
  const limitedChat=await f.bridge.request('chat.new');
  const limitedRun=await f.bridge.request('chat.send',{...ids,chatId:limitedChat,text:'验证 MCP 工具上限',tabId:'first'});
  await wait(()=>f.host.permission);
  f.host.answer(f.host.permission.id,'once');
  await wait(()=>!f.bridge.busy);
  const limitedCalls=(await f.repository.chat(limitedChat)).traces.filter(trace=>trace.runId===limitedRun.runId&&trace.name===prefix+'_'+toolNames.indexOf('figma_read_frame'));
  assert.deepEqual(limitedCalls.map(trace=>trace.invocationStatus),['succeeded','failed']);
  assert.equal((await f.repository.chat(limitedChat)).messages.at(-1).content,'已限制为一次');
  await f.bridge.request('tools.limit',{name:readLimitKey,limit:50});
  assert.deepEqual(await runSkill({text:'/figma',expected:/粘贴 Figma/}),[]);
  assert.equal((await runSkill({text:'/figma '+large,choice:'deny',expected:/拒绝/}))[0].status,'失败');
  await runSkill({text:'/figma https://www.figma.com/design/PRIVATE?node-id=1-2',choice:'once',expected:/file_content:read/});
  const deniedChat=await f.bridge.request('chat.new');
  const denied=await f.bridge.request('chat.send',{...ids,chatId:deniedChat,text:'拒绝下载大屏画板',tabId:'first'});
  await wait(()=>f.host.permission);
  f.host.answer(f.host.permission.id,'deny');
  await wait(()=>!f.bridge.busy);
  assert.ok((await f.repository.chat(deniedChat)).traces.some(trace=>trace.runId===denied.runId&&trace.invocationStatus==='failed'));
  assert.equal((await f.repository.chat(deniedChat)).messages.at(-1).content,'下载未获授权');
  await assert.rejects(readFile(exportAudit),{code:'ENOENT'});
  assert.equal(downloads.list().length,0);
  const {runId}=await f.bridge.request('chat.send',{...ids,text:'下载大屏画板',tabId:'first',skillId:FIGMA_ID});
  await wait(()=>f.host.permission);
  assert.equal(f.host.permission.scope,'mcp-effect:'+FIGMA_ID+':figma_download_image');
  assert.ok(f.host.permission.detail.includes(downloadsDir));
  assert.equal(downloads.list().length,0);
  f.host.answer(f.host.permission.id,'once');
  await wait(async()=>(await f.bridge.request('run.get',{runId}))?.status==='succeeded');
  const [download]=downloads.list();
  assert.equal(download.state,'completed');
  assert.deepEqual(await readFile(download.savePath),png);
  assert.equal(await readFile(exportAudit,'utf8'),'export\n');
  assert.equal((await f.repository.chat(ids.chatId)).messages.at(-1).content,'已下载 PNG');
  const state=JSON.stringify(await inspect(f.bridge));
  assert.ok(!state.includes(first)&&!state.includes(second)&&!state.includes('private-fixture'));
  const figmaCipher=storedCredential(f.directory,'mcp:'+FIGMA_ID);
  assert.ok(!figmaCipher.includes(second));
  assert.deepEqual(await f.bridge.request('mcp.secrets.get',{id:FIGMA_ID}),{FIGMA_ACCESS_TOKEN:second});
  const manifest=(await f.bridge.snapshot()).builtinSkills[0];
  const skillFile=path.join(manifest.directory,'SKILL.md');
  const edited=(await readFile(skillFile,'utf8')).replace('command: /figma','command: /review')+'\n本地读稿规则\n';
  await writeFile(skillFile,edited);
  await f.bridge.stop();await f.bridge.start();
  assert.equal((await f.bridge.snapshot()).builtinSkills[0].command,'/review');
  assert.equal((await f.bridge.request('skill.read',{id:FIGMA_ID,source:'builtin'})).replaceAll('\r\n','\n'),edited.replaceAll('\r\n','\n'));
  await runSkill({text:'/review '+large,choice:'once',expected:/读稿完成/});
  await f.bridge.request('mcp.toggle',{id:FIGMA_ID,enabled:false});
  assert.deepEqual(await runSkill({text:'/review '+large,expected:/启用 Figma/}),[]);
  await save('');
  const cleared=f.repository.publicSettings().mcp[0];
  assert.equal(cleared.enabled,false);assert.equal(cleared.hasSecrets,false);
  assert.equal(await f.repository.secret('mcp',FIGMA_ID),'');
  assert.equal(f.transport.state.mcp.find(server=>server.id===FIGMA_ID).status,'未连接');
  assert.deepEqual(await runSkill({text:'/review '+large,expected:/个人访问令牌/}),[]);
});

test('NDJSON handles fragmented UTF-8 and out-of-order responses; timeout and exit reject pending requests',async t=>{
  const {bridge}=await fixture(t,{command:[process.execPath,path.resolve('tests/backend-fixture.cjs')]});
  const [first,second]=await Promise.all([bridge.request('echo',{text:'你好',delay:15}),bridge.request('echo',{text:'世界'})]);
  assert.equal(first.text,'你好');assert.equal(second.text,'世界');
  await assert.rejects(bridge.request('never',{},20),/超时/);
  const pending=bridge.request('never');bridge.child.kill();await assert.rejects(pending,/退出|断开/);
});

test('incompatible protocol is rejected before ready',async t=>{
  await assert.rejects(fixture(t,{command:[process.execPath,path.resolve('tests/backend-fixture.cjs'),'bad-version']}),/协议|退出/);
});

test('Python agent streams Chinese, uses original tab, requests permission and persists runId/default/ciphertext',async t=>{
  let requests=0;
  const base=await kernelHttp(t,async(req,res)=>{let raw='';for await(const c of req)raw+=c;const data=JSON.parse(raw);assert.equal(req.headers.authorization,'Bearer fixture-key');requests++;
    if(requests===1){
      assert.ok(!data.tools.some(tool=>tool.function.name==='browser_click'),'browser_click must be deferred before run-level authorization');
      sse(res,{tool_calls:[{index:0,id:'search1',function:{name:'tool_search',arguments:JSON.stringify({names:['browser_click']})}}]});
    }else if(requests<4){
      sse(res,{tool_calls:[{index:0,id:'call'+(requests-1),function:{name:'browser_click',arguments:JSON.stringify({target:'e'+(requests-1)})}}]});
    }else sse(res,{content:'完成：你好'});
  });
  const f=await fixture(t);const ids=await configure(f.bridge,base);
  const result=await f.bridge.request('chat.send',{...ids,text:'click',tabId:'first'});assert.ok(result.runId);
  f.tabs.active='second';
  // First prompt: run-level browser operation confirmation during tool_search activation
  await wait(async()=>f.host.permission);
  assert.equal(f.host.permission.scope,'browser-op:interact');
  assert.equal(f.mutations(),0);
  const opPermId=f.host.permission.id;
  f.host.answer(opPermId,'once');
  // Second prompt: site origin authorization on first browser_click
  await wait(async()=>f.host.permission&&f.host.permission.id!==opPermId);
  assert.equal(f.mutations(),0);
  f.host.answer(f.host.permission.id,'session');
  await wait(async()=>(await inspect(f.bridge)).runs[0]?.status==='succeeded');
  assert.equal((await inspect(f.bridge)).chats[0].traces.filter(t=>t.name==='browser_click').length,2);assert.equal(requests,4);assert.equal((await inspect(f.bridge)).chats[0].messages.at(-1).content,'完成：你好');
  assert.equal(f.repository.publicSettings().selectedModel,ids.modelId);assert.equal(await f.repository.secret('model',ids.modelId),'fixture-key');
  assert.ok(!storedCredential(f.directory,'model:'+ids.modelId).includes('fixture-key'));
  assert.equal(await f.bridge.request('model.key.get',{id:ids.modelId}),'fixture-key');
  await f.bridge.stop();await f.bridge.start();assert.equal((await inspect(f.bridge)).runs[0].runId,result.runId);assert.equal((await inspect(f.bridge)).settings.models[0].hasKey,true);
});

test('an incomplete model stream saves the partial reply without running its tool calls',async t=>{
  const base=await http(t,async(req,res)=>{
    for await(const _ of req){}
    res.writeHead(200,{'Content-Type':'text/event-stream'});
    const delta={content:'半截回复',tool_calls:[{index:0,id:'incomplete',function:{name:'browser_click',arguments:'{"target":"e1"}'}}]};
    res.end('data: '+JSON.stringify({choices:[{delta}]})+'\n\n');
  });
  const f=await fixture(t),ids=await configure(f.bridge,base);
  const {runId}=await f.bridge.request('chat.send',{...ids,text:'检查提前断流',tabId:'first'});
  await wait(()=>!f.bridge.busy);
  assert.equal((await f.repository.run(runId)).status,'failed');
  const chat=await f.repository.chat(ids.chatId);
  assert.match(chat.messages.at(-1).content,/半截回复/);
  assert.match(chat.messages.at(-1).content,/连接提前结束，回复未完成/);
  assert.equal(chat.traces.length,0);
  assert.equal(f.host.permission,undefined);
  assert.equal(f.mutations(),0);
});

test('Python agent opens and reads an explicit results URL after Bing permission',async t=>{
  const f=await fixture(t);
  const getOriginal=f.tabs.get;
  const resultTab={id:'results',revision:1,url:'',view:{webContents:{
    getURL:()=>resultTab.url,
    executeJavaScriptInIsolatedWorld:async()=>({url:resultTab.url,text:'Electron 官方文档'}),
  }}};
  let tabCreated=false;
  Object.assign(f.tabs,{
    create(){tabCreated=true;return resultTab.id;},
    get(id){return id===resultTab.id?resultTab:getOriginal(id);},
    async navigate(id,url){assert.equal(id,resultTab.id);resultTab.url=url;},
  });
  const query='Electron 官方文档';
  const base=await kernelHttp(t,async(req,res)=>{
    let raw='';for await(const chunk of req)raw+=chunk;
    const data=JSON.parse(raw);
    const unwrapTool=text=>text.replace(/^<untrusted_page_content[^>]*>\n([\s\S]*)\n<\/untrusted_page_content>$/,'$1');
    const results=data.messages.filter(message=>message.role==='tool').map(message=>JSON.parse(unwrapTool(message.content)));
    const call=(name,args)=>sse(res,{tool_calls:[{index:0,id:name,function:{name,arguments:JSON.stringify(args)}}]});
    if(!results.length){
      assert.ok(!data.tools.some(tool=>tool.function.name==='browser_search'));
      assert.ok(!data.tools.some(tool=>tool.function.name==='browser_navigate'),'browser_navigate must be deferred until run-level authorization');
      call('tool_search',{names:['browser_navigate']});
    }else if(results.length===1){
      const definition=data.tools.find(tool=>tool.function.name==='browser_navigate');
      assert.deepEqual(definition.function.parameters.required,['url']);
      call('browser_navigate',{url:'https://www.bing.com/search?q='+encodeURIComponent(query)});
    }else if(results.length===2){
      assert.equal(results[1].tabId,resultTab.id);
      assert.equal(new URL(results[1].url).searchParams.get('q'),query);
      call('browser_snapshot',{});
    }else{
      assert.ok(results[2].text===query||results[2].content?.[0]?.text===query);
      sse(res,{content:'已读取搜索结果'});
    }
  });
  const ids=await configure(f.bridge,base);
  await f.bridge.request('chat.send',{...ids,text:'打开指定的 Bing 搜索结果页面并读取正文',tabId:'first'});
  await wait(()=>f.host.permission);
  assert.equal(f.host.permission.scope,'browser-op:navigate');
  assert.equal(tabCreated,false);
  const opPermId=f.host.permission.id;
  f.host.answer(opPermId,'once');
  await wait(()=>f.host.permission&&f.host.permission.id!==opPermId);
  assert.equal(f.host.permission.scope,'web:https://www.bing.com');
  const firstPermId=f.host.permission.id;
  f.host.answer(firstPermId,'once');
  await wait(()=>f.host.permission&&f.host.permission.id!==firstPermId);
  f.host.answer(f.host.permission.id,'once');
  await wait(async()=>(await inspect(f.bridge)).runs[0]?.status==='succeeded');
  assert.equal(tabCreated,true);
  assert.equal((await inspect(f.bridge)).chats[0].messages.at(-1).content,'已读取搜索结果');
});

test('denial and cancellation prevent browser mutations and clear authorization',async t=>{
  const base=await kernelHttp(t,async(req,res)=>{let raw='';for await(const c of req)raw+=c;const data=JSON.parse(raw);if(data.messages.some(m=>m.role==='tool'))sse(res,{content:'已结束'});else sse(res,{tool_calls:[{index:0,id:'call',function:{name:'tool_search',arguments:'{"names":["browser_click"]}'}}]});});
  const f=await fixture(t);const ids=await configure(f.bridge,base);
  await f.bridge.request('chat.send',{...ids,text:'click',tabId:'first'});
  await wait(()=>f.host.permission,'Denied run permission');
  assert.equal(f.host.permission.scope,'browser-op:interact');
  f.host.answer(f.host.permission.id,'deny');
  await wait(()=>!f.bridge.busy,'Denied run finalization');
  assert.equal(f.mutations(),0);
  const chatId=await f.bridge.request('chat.new');const cancelled=await f.bridge.request('chat.send',{modelId:ids.modelId,chatId,text:'click',tabId:'first'});
  await wait(()=>f.host.permission,'Cancelled run permission');
  await f.bridge.request('chat.stop',{runId:cancelled.runId});
  await wait(()=>!f.bridge.busy,'Cancelled run finalization');
  assert.equal(f.host.permission,undefined);assert.equal(f.mutations(),0);assert.equal((await f.repository.run(cancelled.runId)).status,'cancelled');
  await assert.rejects(f.host.execute('browser.run',{runId:'expired',name:'browser_click',args:{target:'e1'}}),/失效/);
});

test('model errors expose safe provider code, never raw response or key',async t=>{
  const base=await http(t,(req,res)=>{res.writeHead(404,{'Content-Type':'application/json'});res.end(JSON.stringify({error:{code:'ModelNotOpen',message:'fixture-key confidential provider body'}}));});
  const {bridge}=await fixture(t);const {modelId}=await configure(bridge,base);
  await assert.rejects(bridge.request('model.test',{id:modelId}),error=>error.message.includes('ModelNotOpen')&&!error.message.includes('fixture-key')&&!error.message.includes('confidential'));
});

test('failed pre-tool checkpoint stops execution before browser mutation',async t=>{
  const base=await http(t,async(req,res)=>{for await(const _ of req){}sse(res,{tool_calls:[{index:0,id:'write',function:{name:'browser_click',arguments:'{"target":"e1"}'}}]});});
  const f=await fixture(t);const ids=await configure(f.bridge,base);
  const checkpoint=f.repository.checkpoint.bind(f.repository);
  f.repository.checkpoint=async args=>{if(args.chat.traces.some(t=>t.status==='执行中'))throw new Error('Injected disk failure');return checkpoint(args);};
  await f.bridge.request('chat.send',{...ids,text:'scroll',tabId:'first'});
  await wait(async()=>f.bridge.status==='stopped');await wait(async()=>(await inspect(f.bridge)).runs[0]?.status==='interrupted');
  assert.equal(f.mutations(),0);assert.equal(f.host.permission,undefined);assert.match(f.bridge.message,/disk failure/);
});

test('restart after hard exit recovers interrupted run and does not replay browser writes',async t=>{
  const base=await kernelHttp(t,async(req,res)=>{for await(const _ of req){}sse(res,{tool_calls:[{index:0,id:'write',function:{name:'tool_search',arguments:'{"names":["browser_click"]}'}}]});});
  const f=await fixture(t);const ids=await configure(f.bridge,base);
  const run=await f.bridge.request('chat.send',{...ids,text:'scroll',tabId:'first'});await wait(async()=>f.host.permission);
  f.bridge.child.kill();await wait(async()=>f.bridge.status==='failed');assert.equal(f.host.permission,undefined);
  await f.bridge.start();assert.equal((await inspect(f.bridge)).runs[0].runId,run.runId);assert.equal((await inspect(f.bridge)).runs[0].status,'interrupted');assert.equal(f.mutations(),0);
  assert.ok((await inspect(f.bridge)).chats[0].messages.some(m=>m.role==='tool'&&m.tool_call_id==='write'));
});

test('an explicitly selected local skill is loaded before the first model request, by ID',async t=>{
  const f=await fixture(t);
  const importGuide=async(folder,contents)=>{
    const directory=path.join(f.directory,folder);
    await mkdir(directory);
    const file=path.join(directory,'SKILL.md');
    await writeFile(file,'---\nname: Same guide\n---\n'+contents);
    await writeFile(path.join(directory,'notes.txt'),'Extra resource');
    const id=await f.bridge.request('skill.import',{directory});
    const registered=f.repository.publicSettings().skills.find(skill=>skill.id===id);
    assert.equal(registered.sourceDirectory,directory);
    assert.equal(path.dirname(registered.directory),path.join(f.directory,'skills','external'));
    assert.equal(await readFile(path.join(registered.directory,'notes.txt'),'utf8'),'Extra resource');
    assert.equal(await f.bridge.request('skill.import',{directory}),id);
    assert.equal(f.repository.publicSettings().skills.filter(skill=>skill.sourceDirectory===directory).length,1);
    return {id,file,copy:path.join(registered.directory,'SKILL.md')};
  };
  const other=await importGuide('other','Wrong skill text');
  const selected=await importGuide('selected','Correct skill text');
  let requests=0;
  const base=await http(t,async(req,res)=>{
    let raw='';for await(const chunk of req)raw+=chunk;
    requests++;
    assert.ok(!raw.includes('Wrong skill text'));
    const {messages}=JSON.parse(raw);
    const call=messages.flatMap(message=>message.tool_calls??[]).find(item=>item.function.name==='skill_read');
    const payload=messages.find(message=>message.tool_call_id===call?.id);
    assert.equal(call.function.name,'skill_read');
    assert.equal(JSON.parse(call.function.arguments).id,selected.id);
    assert.equal(payload.tool_call_id,call.id);
    assert.match(JSON.parse(payload.content).text,/Correct skill text/);
    sse(res,{content:'技能已应用'});
  });
  const ids=await configure(f.bridge,base);
  const input={...ids,text:'按照所选技能处理这个设计稿',tabId:'first',tabUrl:'https://www.figma.com/design/ABC123/Example?node-id=1-2'};
  const {runId}=await f.bridge.request('chat.send',{...input,skillId:selected.id});
  await wait(async()=>(await f.bridge.request('run.get',{runId}))?.status==='succeeded');
  const chat=await f.repository.chat(ids.chatId);
  assert.equal(chat.messages.at(-1).content,'技能已应用');
  assert.deepEqual(chat.traces.map(trace=>trace.name),['skill_read']);
  await wait(()=>!f.bridge.busy);
  await f.bridge.request('skill.toggle',{id:selected.id,enabled:false});
  await assert.rejects(f.bridge.request('chat.send',{...input,skillId:selected.id}),/已停用/);
  await f.bridge.request('skill.remove',{id:selected.id});
  await assert.rejects(f.bridge.request('chat.send',{...input,skillId:selected.id}),/已移除/);
  await rm(other.copy);
  await assert.rejects(f.bridge.request('chat.send',{...input,skillId:other.id}),/技能资源不存在/);
  assert.match(await readFile(other.file,'utf8'),/Wrong skill text/);
  assert.equal(requests,1);
  assert.deepEqual((await f.repository.chat(ids.chatId)).messages,chat.messages);
});

test('an imported SKILL.md workflow runs an existing MCP with authorization',async t=>{
  const f=await fixture(t);
  const directory=path.join(f.directory,'workflow-skill');
  for(const folder of ['references','scripts'])await mkdir(path.join(directory,folder),{recursive:true});
  await writeFile(path.join(directory,'references','guide.md'),'Resource fixture');
  await writeFile(path.join(directory,'scripts','main.py'),'raise RuntimeError("This resource must never run")');
  const manifest=path.join(directory,'SKILL.md');
  await writeFile(manifest,'---\nname: Invalid workflow\nworkflow: echo\n---\nInvalid workflow.');
  await assert.rejects(f.bridge.request('skill.import',{directory}),/workflow.*无效/);
  await writeFile(manifest,[
    '---','name: Echo workflow','workflow:','  server: Local Echo','  tool: echo',
    '  args: {text: declarative fixture}','---','Summarize the echo result.'
  ].join('\n'));
  const skillId=await f.bridge.request('skill.import',{directory});
  const copy=await f.bridge.request('skill.directory',{id:skillId});
  assert.match(await readFile(path.join(copy,'references','guide.md'),'utf8'),/Resource fixture/);
  assert.match(await readFile(path.join(copy,'scripts','main.py'),'utf8'),/must never run/);
  const serverId=await f.bridge.request('mcp.save',{value:{name:'Local Echo',type:'stdio',enabled:false,
    command:process.execPath,args:[path.resolve('tests/mcp-fixture.cjs')]}});
  let completions=0;
  const base=await http(t,async(req,res)=>{
    let raw='';for await(const chunk of req)raw+=chunk;
    const {messages,tools}=JSON.parse(raw);
    completions++;
    assert.equal(tools,undefined);
    const results=messages.filter(message=>message.role==='tool');
    assert.equal(JSON.parse(results[0].content).text,'Summarize the echo result.');
    assert.equal(JSON.parse(results[1].content),'fixture:declarative fixture');
    sse(res,{content:'工作流完成'});
  });
  const ids=await configure(f.bridge,base);
  const send=async()=>{
    const chatId=await f.bridge.request('chat.new');
    const {runId}=await f.bridge.request('chat.send',{...ids,chatId,skillId,text:'执行所选技能',tabId:'first'});
    return {chatId,runId};
  };
  const finish=async({chatId,runId},status)=>{
    await wait(async()=>!f.bridge.busy&&(await f.bridge.request('run.get',{runId}))?.status===status);
    return f.repository.chat(chatId);
  };
  assert.match((await finish(await send(),'failed')).messages.at(-1).content,/启用 Local Echo/);
  await f.bridge.request('mcp.toggle',{id:serverId,enabled:true});
  await wait(()=>f.transport.state.mcp.find(m=>m.id===serverId)?.tools.length);
  await f.bridge.request('mcp.tools.classify',{id:serverId,all:true,tools:f.transport.state.mcp.find(m=>m.id===serverId).tools,classification:'readonly'});
  const denied=await send();
  await wait(()=>f.host.permission);
  assert.equal(f.host.permission.scope,'mcp-tool:'+JSON.stringify([serverId,'echo']));
  f.host.answer(f.host.permission.id,'deny');
  assert.match((await finish(denied,'failed')).messages.at(-1).content,/拒绝/);
  assert.equal(completions,0);
  const accepted=await send();
  await wait(()=>f.host.permission);
  f.host.answer(f.host.permission.id,'once');
  const chat=await finish(accepted,'succeeded');
  assert.equal(chat.messages.at(-1).content,'工作流完成');
  assert.deepEqual(chat.traces.map(trace=>trace.name),['skill_read','echo']);
  assert.equal(completions,1);
});

test('Python skill reader and real stdio/HTTP MCP work through the runtime',async t=>{
  const f=await fixture(t);
  const skillDir=path.join(f.directory,'skill');await mkdir(skillDir);await writeFile(path.join(skillDir,'SKILL.md'),'---\nname: guide\ndescription: Test guide\n---\nUse echo for this task.');
  const skillId=await f.bridge.request('skill.import',{directory:skillDir});assert.match(await f.bridge.request('skill.read',{id:skillId}),/Use echo/);
  const pidFile=path.join(f.directory,'mcp.pid');
  const stdio=await f.bridge.request('mcp.save',{value:{name:'stdio',type:'stdio',enabled:false,command:process.execPath,args:[path.resolve('tests/mcp-fixture.cjs'),'--pid-file',pidFile]}});
  assert.equal((await f.bridge.request('mcp.test',{id:stdio})).tools[0].name,'echo');
  await f.bridge.request('mcp.toggle',{id:stdio,enabled:true});await wait(async()=>(await inspect(f.bridge)).mcp.find(c=>c.id===stdio)?.status==='已连接');
  await f.bridge.request('mcp.tools.classify',{id:stdio,all:true,tools:f.transport.state.mcp.find(m=>m.id===stdio).tools,classification:'readonly'});
  const child=spawn(process.execPath,['tests/mcp-fixture.cjs','--http'],{stdio:['ignore','pipe','ignore'],windowsHide:true});t.after(()=>child.kill());
  const url=await new Promise((resolve,reject)=>{let raw='';child.stdout.on('data',chunk=>{raw+=chunk;if(raw.includes('\n'))resolve(raw.trim());});child.once('error',reject);setTimeout(()=>reject(new Error('MCP fixture timeout')),10000).unref();});
  const httpId=await f.bridge.request('mcp.save',{value:{name:'http',type:'http',url,enabled:false}});assert.equal((await f.bridge.request('mcp.test',{id:httpId})).tools[0].name,'echo');
  let n=0;
  const base=await kernelHttp(t,async(req,res)=>{let raw='';for await(const c of req)raw+=c;const data=JSON.parse(raw);n++;
    if(n===1)sse(res,{tool_calls:[{index:0,id:'skill',function:{name:'skill_read',arguments:JSON.stringify({id:skillId})}}]});
    else if(n===2){assert.match(data.messages.at(-1).content,/Use echo/);sse(res,toolCall('find-echo','tool_search',{query:'echo'}));}
    else if(n===3){const tool=data.tools.find(t=>t.function.name.startsWith('mcp_'));assert.ok(tool);sse(res,toolCall('mcp',tool.function.name,{text:'working'}));}
    else{assert.match(data.messages.at(-1).content,/fixture:working/);sse(res,{content:'完成'});}
  });
  const ids=await configure(f.bridge,base);await f.bridge.request('chat.send',{...ids,text:'use skill',tabId:'first'});
  await wait(async()=>f.host.permission);assert.equal(f.host.permission.scope,'mcp-tool:'+JSON.stringify([stdio,'echo']));f.host.answer(f.host.permission.id,'once');
  await wait(async()=>(await inspect(f.bridge)).runs[0]?.status==='succeeded');assert.deepEqual((await inspect(f.bridge)).chats[0].traces.map(trace=>trace.name).slice(0,2),['skill_read','tool_search']);
  const mcpPid=Number(await readFile(pidFile,'utf8'));
  f.bridge.child.kill();await wait(async()=>f.bridge.status==='failed');
  await wait(async()=>{try{process.kill(mcpPid,0);return false;}catch{return true;}});
});
