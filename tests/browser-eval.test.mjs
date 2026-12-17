import test from 'node:test';
import assert from 'node:assert/strict';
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
