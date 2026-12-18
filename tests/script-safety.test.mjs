import test from 'node:test';
import assert from 'node:assert/strict';
import {parseBrowserScript,classifyBrowserEvalScript} from '../dist/desktop/script-safety.js';
import {prepareBrowserEval} from '../dist/desktop/browser-eval.js';

test('script parsing preserves expression/body compatibility and auto-invokes top-level function expressions',()=>{
  assert.equal(parseBrowserScript('document.title').format,'expression');
  assert.equal(parseBrowserScript('document.title; // comment').format,'expression');
  assert.equal(parseBrowserScript('const a=1; return a;').format,'body');
  assert.equal(parseBrowserScript('await Promise.resolve(1)').format,'expression');
  assert.equal(parseBrowserScript('()=>42').format,'function');
  assert.equal(parseBrowserScript('async function(){ return 1; }').format,'function');
  assert.equal(parseBrowserScript('function(){ return 1; }; // comment').format,'function');
  assert.equal(parseBrowserScript('()=>42','expression').format,'expression');
  assert.equal(parseBrowserScript('async ({args})=>args','function').format,'function');
  assert.throws(()=>parseBrowserScript('const x = (;'),e=>e.code==='EVAL_SYNTAX'&&!e.executionStarted);
  assert.throws(()=>parseBrowserScript('42','function'),/函数/);
  assert.throws(()=>parseBrowserScript('const a = 1; return a;','function'),/format="body"/);
});

test('authorization hints ignore comments and strings and conservatively flag effects and dynamic calls',()=>{
  for(const source of ['document.title','/* fetch() */ "click fetch"','Array.from(document.querySelectorAll("td")).map(el=>el.textContent)','console.log("fetch"); return 1;','Object.keys(window.__DVSDK__ || {})','JSON.stringify(Array.isArray([]))']){
    const classified=classifyBrowserEvalScript(source);
    assert.equal(classified.classification,'readonly',source);
    assert.equal(classified.highRisk,false,source);
  }
  for(const source of ['document.body.innerHTML=""','document.querySelector("button").click()']){
    const classified=classifyBrowserEvalScript(source);
    assert.equal(classified.classification,'side_effect',source);
    assert.equal(classified.highRisk,false,source);
  }
  for(const source of ['fetch("/")','document.cookie="x=y"','localStorage.setItem("x","y")','window.open("/")','eval("1")','new Function("return 1")','import("./x.js")']){
    const classified=classifyBrowserEvalScript(source);
    assert.equal(classified.readOnly,false,source);
    assert.equal(classified.highRisk,true,source);
  }
  for(const source of ['window["fe"+"tch"]("/")','window.SDK.getState()','({get a(){return fetch("/")}}).a','const x = (;']){
    assert.equal(classifyBrowserEvalScript(source).readOnly,false,source);
  }
});

test('eval contract rejects malformed input before authorization and binds references to one document',()=>{
  for(const args of [{},{script:''},{script:'a'.repeat(20001)},{script:'1',timeoutMs:499},{script:'1',timeoutMs:1.5},{script:'1',args:[]},{script:'1',ref:'x',refs:{a:'x'}},{script:'1',format:'guess'},{script:'1',other:true},{script:'1',refs:{}},{script:'1',tabId:''},{script:'1',files:{}},{script:'1',files:[]},{script:'1',files:{a:'relative/path.png'}},{script:'1',files:{a:{type:'attachment',id:'not-uuid'}}},{script:'1',files:{a:{type:'url',url:'https://a.test/x.png'}}}]){
    assert.throws(()=>prepareBrowserEval(args,1),e=>e.code==='EVAL_INVALID_ARGUMENT'&&!e.executionStarted);
  }
  const withFiles=prepareBrowserEval({script:'({files})=>files.a.name',files:{a:process.platform==='win32'?'C:\\tmp\\a.png':'/tmp/a.png',b:{type:'attachment',id:'662d5bea-950c-4bac-b936-aa56da8d735d'}}},1);
  assert.equal(withFiles.fileBindings.length,2);
  assert.equal(withFiles.fileBindings[0].source.type,'file');
  assert.equal(withFiles.fileBindings[1].source.type,'attachment');
  const a={},b={};
  const documents=new Map([['f0',{frameId:'f0',token:'a',runner:a,url:'https://a.test'}],['child',{frameId:'child',token:'b',runner:b,url:'https://b.test'}]]);
  const snapshot={revision:1,prefix:'p',documents,frames:new Map([['p-1',a],['p-2',b]])};
  assert.equal(prepareBrowserEval({script:'1',ref:'p-2'},1,snapshot).identity.frameId,'child');
  assert.throws(()=>prepareBrowserEval({script:'1',refs:{a:'p-1',b:'p-2'}},1,snapshot),e=>e.code==='EVAL_CROSS_FRAME');
  assert.throws(()=>prepareBrowserEval({script:'1',ref:'p-2',frameId:'f0'},1,snapshot),e=>e.code==='EVAL_CROSS_FRAME');
  assert.throws(()=>prepareBrowserEval({script:'1',ref:'p-1'},2,snapshot),e=>e.code==='EVAL_STALE_REFERENCE');
});
