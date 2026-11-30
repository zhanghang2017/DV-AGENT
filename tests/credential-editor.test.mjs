import test from 'node:test';
import assert from 'node:assert/strict';
import {createCredentialEditor} from '../dist/ui/credential-editor.js';

const deferred=()=>{let resolve,reject;const promise=new Promise((yes,no)=>{resolve=yes;reject=no;});return {promise,resolve,reject};};
function fixture(read){const input={value:'',disabled:false},submit={disabled:false},status={textContent:''};return {input,submit,status,editor:createCredentialEditor({input,submit,status,read})};}

test('credential editor blocks edits during reads, displays loaded text and tracks changes',async()=>{
  const pending=deferred(),f=fixture(()=>pending.promise),loading=f.editor.load('model');
  assert.equal(f.input.disabled,true);assert.equal(f.submit.disabled,true);assert.equal(f.editor.loading,true);
  pending.resolve('actual-key');await loading;
  assert.equal(f.input.value,'actual-key');assert.equal(f.input.disabled,false);assert.equal(f.submit.disabled,false);
  assert.equal(f.editor.changed,false);f.input.value='replacement';assert.equal(f.editor.changed,true);
  f.editor.reset();assert.equal(f.input.value,'');assert.equal(f.editor.changed,false);assert.equal(f.status.textContent,'');
});

test('switching or closing credential editors discards stale responses and failures',async()=>{
  const reads=[deferred(),deferred(),deferred()],f=fixture(()=>reads.shift().promise);
  const [first,second,last]=[...reads];
  const a=f.editor.load('a'),b=f.editor.load('b');
  first.resolve('wrong-key');await a;
  assert.equal(f.input.value,'');assert.equal(f.submit.disabled,true);
  second.resolve('correct-key');await b;assert.equal(f.input.value,'correct-key');
  const c=f.editor.load('c');f.editor.reset();last.reject(new Error('unavailable'));await c;
  assert.equal(f.input.value,'');assert.equal(f.status.textContent,'');assert.equal(f.submit.disabled,false);
});

test('failed reads allow replacement values and new configurations do not read secrets',async()=>{
  let calls=0;const f=fixture(async()=>{calls++;throw new Error('unavailable');});
  await f.editor.load();assert.equal(calls,0);
  await f.editor.load('model');assert.equal(calls,1);
  assert.equal(f.input.value,'');assert.ok(f.status.textContent);assert.equal(f.editor.loading,false);
  f.input.value='replacement';assert.equal(f.editor.changed,true);assert.equal(f.submit.disabled,false);
});
