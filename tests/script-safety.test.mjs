import test from 'node:test';
import assert from 'node:assert/strict';
import {parseBrowserScript,classifyBrowserEvalScript} from '../dist/desktop/script-safety.js';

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
