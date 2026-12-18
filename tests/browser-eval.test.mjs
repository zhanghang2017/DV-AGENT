import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import {BrowserEvalService,prepareBrowserEval} from '../dist/desktop/browser-eval.js';
import {BrowserTools} from '../dist/desktop/browser-tools.js';
import {DesktopHost} from '../dist/desktop/host.js';
import {BackendBridge} from '../dist/desktop/backend.js';
import {evalPage} from './helpers/eval-page.mjs';
import {withDebugger} from '../dist/desktop/browser-cdp-session.js';

const evaluationTarget=()=>({tabId:'t',revision:1,url:'https://designer.test/app',check:()=>true});

test('CDP leases serialize operations and never detach a replacement connection',async()=>{
  const {page}=evalPage();
  let release;
  const gate=new Promise(resolve=>{release=resolve});
  const started=[];
  const signal=new AbortController().signal;
  const first=withDebugger(page,signal,async()=>{started.push(1);await gate});
  const second=withDebugger(page,signal,async()=>{started.push(2)});
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(started,[1]);release();
  await Promise.all([first,second]);assert.deepEqual(started,[1,2]);
  await withDebugger(page,signal,async()=>{page.debugger.emit('detach',{},'replaced');page.debugger.attach()});
  assert.equal(page.debugger.isAttached(),true);
  assert.equal(page.debugger.listenerCount('detach'),0);
});

test('CDP evaluator returns structured data, scoped logs, undefined and page exceptions',async()=>{
  const {page}=evalPage();
  const service=new BrowserEvalService();
  const execute=input=>service.execute(page,prepareBrowserEval(input,1),evaluationTarget(),new AbortController().signal);
  const result=await execute({script:'console.log("diagnostic"); return {answer:42};'});
  assert.equal(result.value.answer,42);
  assert.deepEqual(result.logs,[{level:'log',text:'diagnostic'}]);
  assert.equal(result.executionState,'completed');
  assert.equal(result.tabId,'t');
  assert.ok(result.executionId);
  assert.equal((await execute({script:'const a=1;'})).undefinedResult,true);
  assert.equal((await execute({script:'const args=7; const refs={value:8}; return args+refs.value;'})).value,15);
  assert.equal((await execute({script:'({args})=>args.value',format:'function',args:{value:'quote"\n\\'}})).value,'quote"\n\\');
  assert.equal((await execute({script:'async function({args}){ return args.n + 1; }',args:{n:41}})).value,42);
  const fnExpr=await execute({script:'()=>42',format:'expression'});
  assert.equal(fnExpr.functionResult,true);
  assert.match(fnExpr.note,/format="function"/);
  const cyclic=await execute({script:'const a={};a.self=a;return a;'});
  assert.equal(cyclic.value.self,'[Circular]');
  assert.equal(JSON.stringify((await execute({script:'[, , 3]'})).value),'[null,null,3]');
  await assert.rejects(execute({script:'throw new TypeError("fixture")'}),e=>e.code==='EVAL_SCRIPT_ERROR'&&e.executionStarted&&e.errorName==='TypeError'&&e.scriptStack.includes('fixture'));
  assert.equal(page.debugger.isAttached(),false);
  assert.equal(page.debugger.listenerCount('message'),0);
});

test('timed-out execution is not retried and remains quarantined until the target document changes',async()=>{
  const {page}=evalPage();
  const send=page.debugger.sendCommand;
  let executions=0;
  page.debugger.sendCommand=async(method,params)=>{
    if(method==='Runtime.callFunctionOn'){executions++;return new Promise(()=>{});}
    return send(method,params);
  };
  const service=new BrowserEvalService(),target=evaluationTarget();
  const prepared=prepareBrowserEval({script:'1',timeoutMs:500},1);
  await assert.rejects(service.execute(page,prepared,target,new AbortController().signal),e=>e.code==='EVAL_TIMEOUT'&&e.executionStarted&&e.executionPending);
  await assert.rejects(service.execute(page,prepared,target,new AbortController().signal),e=>e.code==='EVAL_BUSY'&&!e.executionStarted);
  assert.equal(executions,1);
  assert.equal(page.debugger.listenerCount('message'),0);
  page.debugger.sendCommand=send;
  await assert.rejects(service.execute(page,prepared,{...target,revision:2,url:target.url+'#spa'},new AbortController().signal),e=>e.code==='EVAL_BUSY');
  assert.equal(executions,1);
});

test('active cancellation produces an unknown outcome and never retries the operation',async()=>{
  const {page}=evalPage();
  const send=page.debugger.sendCommand;
  const controller=new AbortController();
  let executions=0;
  page.debugger.sendCommand=async(method,params)=>{
    if(method==='Runtime.callFunctionOn'){executions++;controller.abort();return new Promise(()=>{});}
    return send(method,params);
  };
  await assert.rejects(new BrowserEvalService().execute(page,prepareBrowserEval({script:'1'},1),evaluationTarget(),controller.signal),e=>e.code==='EVAL_CANCELLED'&&e.executionStarted);
  assert.equal(executions,1);
  assert.equal(page.debugger.isAttached(),false);
  await assert.rejects(new BrowserEvalService().execute(page,prepareBrowserEval({script:'1'},1),evaluationTarget(),controller.signal),e=>e.executionStarted===false&&typeof e.code==='string');
});

test('DevTools connections are not hijacked and protected pages fail before authorization',async()=>{
  const {page}=evalPage();page.debugger.attach();
  await assert.rejects(new BrowserEvalService().execute(page,prepareBrowserEval({script:'1'},1),evaluationTarget(),new AbortController().signal),e=>e.code==='CDP_BUSY'&&!e.executionStarted);
  assert.equal(page.debugger.isAttached(),true);
  const tools=new BrowserTools({get:()=>({id:'t',revision:1,view:{webContents:page}})});
  let permissions=0;
  await assert.rejects(tools.run('browser_eval',{script:'1'},{tabId:'t'},async()=>{permissions++},new AbortController().signal,{protectedTabs:new Set(['t'])}),e=>e.code==='EVAL_TAB_FORBIDDEN');
  assert.equal(permissions,0);
});

test('explicit tab evaluation preserves task and UI selection and rejects shared-only grants',async()=>{
  const a=evalPage('https://a.test/'),b=evalPage('https://b.test/');
  const items=[{id:'a',url:'https://a.test/',revision:1,view:{webContents:a.page}},{id:'b',url:'https://b.test/',revision:1,view:{webContents:b.page}}];
  let selected=0;
  const host=new DesktopHost({items,get:id=>items.find(t=>t.id===id),select:()=>selected++},()=>{},()=>{},()=>true,undefined,undefined,()=>true);
  host.register({runId:'r',chatId:'c',tabId:'a',sharedTabGrants:[{id:'b',grantedOrigin:'https://b.test'}]});
  const execute=()=>host.execute('browser.run',{runId:'r',name:'browser_eval',args:{tabId:'b',script:'1+1'}});
  await assert.rejects(execute(),e=>e.code==='EVAL_TAB_FORBIDDEN'&&!e.executionStarted);
  host.active.agentTabs.add('b');
  const result=await execute();
  assert.equal(result.tabId,'a');assert.equal(result.result.tabId,'b');assert.equal(result.result.value,2);
  assert.equal(host.active.target.tabId,'a');assert.equal(selected,0);
  host.cancel('r');
  await assert.rejects(execute(),e=>e.executionStarted===false&&e.executionState==='not_started');
});

test('desktop error transport keeps bounded eval metadata for the Python execution ledger',async()=>{
  const sent=[];
  const bridge=new BackendBridge({host:async()=>{throw Object.assign(new Error('fixture'),{code:'EVAL_SCRIPT_ERROR',executionStarted:true,executionId:'e',scriptStack:'fixture stack',secret:'do not send'})}});
  bridge.send=async message=>{sent.push(message)};
  await bridge.respond({id:'r',method:'browser.run',params:{}},0);
  assert.deepEqual(sent[0].error,{code:'EVAL_SCRIPT_ERROR',message:'fixture',data:{executionStarted:true,executionId:'e',scriptStack:'fixture stack'}});
});

test('browser_eval injects local files and chat attachments as scoped File objects without global window pollution',async()=>{
  const tmpDir=await fs.mkdtemp(path.join(os.tmpdir(),'dv-eval-files-'));
  const pngBytes=Buffer.from([137,80,78,71,13,10,26,10,0,0,0,13,73,72,68,82]);
  const pngPath=path.join(tmpDir,'banner.png');
  await fs.writeFile(pngPath,pngBytes);
  try{
    const {page,context}=evalPage('https://designer.test/app');
    const tools=new BrowserTools({get:()=>({id:'t',revision:1,title:'Designer',view:{webContents:page}})});
    const grants=[];
    const attachmentId='662d5bea-950c-4bac-b936-aa56da8d735d';
    const result=await tools.run(
      'browser_eval',
      {
        script:'async ({files, args}) => ({ bgName: files.bg.name, bgType: files.bg.type, bgSize: files.bg.size, bgIsFile: files.bg instanceof File, attName: files.att.name, attType: files.att.type, attSize: files.att.size, tag: args.tag, hasGlobal: "__DV_AGENT_IMAGES__" in window })',
        args:{tag:'ok'},
        files:{bg:pngPath,att:{type:'attachment',id:attachmentId}},
      },
      {tabId:'t'},
      async(scope,detail,options)=>{grants.push({scope,detail,options});},
      new AbortController().signal,
      {
        resolveAttachment:async id=>{
          assert.equal(id,attachmentId);
          return {bytes:Buffer.from('{"k":1}'),filename:'spec.json',mimeType:'application/json'};
        },
      },
    );
    assert.deepEqual({...result.value},{
      bgName:'banner.png',
      bgType:'image/png',
      bgSize:pngBytes.length,
      bgIsFile:true,
      attName:'spec.json',
      attType:'application/json',
      attSize:7,
      tag:'ok',
      hasGlobal:false,
    });
    assert.equal('__DV_AGENT_IMAGES__' in context,false);
    // Local file requires critical file authorization and eval scope is never downgraded to readonly web:
    assert.ok(grants.some(g=>g.scope.startsWith('file:')&&g.options?.critical===true));
    assert.ok(grants.some(g=>g.scope==='web-eval-attachment:https://designer.test:'+attachmentId));
    assert.ok(grants.some(g=>g.scope==='web-eval:https://designer.test'));

    // Missing file fails before execution without triggering authorization
    grants.length=0;
    await assert.rejects(
      tools.run('browser_eval',{script:'({files})=>files.missing.name',files:{missing:path.join(tmpDir,'nope.png')}},{tabId:'t'},async(scope)=>{grants.push({scope});},new AbortController().signal),
      e=>e.code==='EVAL_INVALID_ARGUMENT'&&e.executionStarted===false,
    );
    assert.equal(grants.length,0);
  }finally{
    await fs.rm(tmpDir,{recursive:true,force:true});
  }
});

test('browser_eval file injection fails fast on CDP chunk exceptionDetails and binds cross-origin iframe file auth',async()=>{
  const tmpDir=await fs.mkdtemp(path.join(os.tmpdir(),'dv-eval-p1-'));
  const filePath=path.join(tmpDir,'doc.txt');
  await fs.writeFile(filePath,Buffer.from('hello-world'));
  try{
    // 1. P1-2: CDP chunk injection exception must abort before script execution
    const {page:badPage}=evalPage('https://designer.test/app');
    const origSend=badPage.debugger.sendCommand.bind(badPage.debugger);
    badPage.debugger.sendCommand=async(method,params,sessionId)=>{
      if(method==='Runtime.callFunctionOn'&&typeof params?.functionDeclaration==='string'&&params.functionDeclaration.includes('atob(b64)')){
        return {result:{type:'object',subtype:'error'},exceptionDetails:{text:'Uncaught Error: chunk decode failed'}};
      }
      return origSend(method,params,sessionId);
    };
    const badTools=new BrowserTools({get:()=>({id:'t',revision:1,view:{webContents:badPage}})});
    await assert.rejects(
      badTools.run('browser_eval',{script:'({files})=>files.f.size',files:{f:filePath}},{tabId:'t'},async()=>{},new AbortController().signal),
      e=>e.code==='EVAL_CONTEXT_ERROR'&&e.executionStarted===false&&/分片注入失败/.test(e.message),
    );

    // 2. P1-3: Cross-origin iframe file authorization must bind to iframe origin rather than top-level URL
    const {page:topPage}=evalPage('https://designer.test/host');
    const tools=new BrowserTools({get:()=>({id:'t',revision:1,title:'Host Page',view:{webContents:topPage}})});
    tools.snapshots.set('t',{
      revision:1,
      prefix:'s1',
      frames:new Map(),
      documents:new Map([
        ['f0',{frameId:'f0',url:'https://designer.test/host',token:'tok-top',cdpFrameId:'frame-1'}],
        ['f1',{frameId:'f1',url:'https://iframe.vendor.test/upload',token:'tok-child',cdpFrameId:'frame-2'}],
      ]),
      elements:new Map(),
      boxes:[],
    });
    const grants=[];
    await assert.rejects(
      tools.run(
        'browser_eval',
        {script:'({files})=>files.f.name',frameId:'f1',files:{f:filePath}},
        {tabId:'t'},
        async(scope,detail,options)=>{
          grants.push({scope,detail,options});
          throw Object.assign(new Error('denied'),{code:'WEB_AUTH_DENIED'});
        },
        new AbortController().signal,
      ),
      /denied/,
    );
    assert.equal(grants.length,1);
    assert.ok(grants[0].scope.startsWith('file:https://iframe.vendor.test:'),`unexpected scope: ${grants[0].scope}`);
    assert.equal(grants[0].options?.critical,true);
    assert.match(grants[0].detail,/目标站点: https:\/\/iframe\.vendor\.test \(frame: f1\)/);
    assert.match(grants[0].detail,/顶层页面: https:\/\/designer\.test/);
  }finally{
    await fs.rm(tmpDir,{recursive:true,force:true});
  }
});
