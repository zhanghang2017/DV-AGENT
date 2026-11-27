import test from 'node:test';
import assert from 'node:assert/strict';
import {createComposer} from '../dist/ui/composer.js';

const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b;});return {promise,resolve,reject};};
function fixture(options={}){
  const state={ready:true,running:false,hasModel:true,text:'  hello  ',sent:[],stops:0,configured:0,...options};
  const composer=createComposer({status:()=>state,getText:()=>state.text,setText:text=>{state.text=text;},
    submit:async text=>{state.sent.push(text);await state.sendGate?.promise;state.running=true;},
    stop:async()=>{state.stops++;await state.stopGate?.promise;state.running=false;},
    configure:()=>state.configured++,changed:()=>{}});
  return {state,composer};
}
test('submission lock covers repeated clicks and Enter before the host acknowledges',async()=>{
  const sendGate=deferred(),{state,composer}=fixture({sendGate});
  const sending=composer.send();assert.equal(composer.phase(),'submitting');
  await composer.send();await composer.send();assert.deepEqual(state.sent,['hello']);
  sendGate.resolve();await sending;assert.equal(state.text,'');assert.equal(composer.phase(),'running');
});
test('editing the next draft while submitting preserves it after acknowledgement',async()=>{
  const sendGate=deferred(),{state,composer}=fixture({sendGate});const sending=composer.send();
  state.text='next message';sendGate.resolve();await sending;assert.equal(state.text,'next message');
  await composer.send();assert.equal(state.sent.length,1);
  await composer.stop();assert.equal(composer.phase(),'ready');
});
test('failed submission keeps the draft and permits a manual retry without automatic resending',async()=>{
  const sendGate=deferred(),{state,composer}=fixture({sendGate});const sending=composer.send();
  sendGate.reject(new Error('offline'));await assert.rejects(sending,/offline/);
  assert.equal(state.text,'  hello  ');assert.equal(composer.phase(),'ready');assert.equal(state.sent.length,1);
  state.sendGate=null;await composer.send();assert.equal(state.sent.length,2);
});
test('empty, whitespace and offline submissions never reach the host; missing model opens configuration',async()=>{
  const {state,composer}=fixture({text:'   '});await composer.send();assert.equal(composer.phase(),'empty');
  state.text='hello';state.ready=false;await composer.send();assert.equal(composer.phase(),'offline');
  state.ready=true;state.hasModel=false;await composer.send();assert.equal(state.configured,1);assert.equal(state.sent.length,0);
});
test('stop lock prevents duplicate cancellation and failure restores the active task control',async()=>{
  const stopGate=deferred(),{state,composer}=fixture({running:true,stopGate});const stopping=composer.stop();
  assert.equal(composer.phase(),'stopping');await composer.stop();await composer.send();assert.equal(state.stops,1);assert.equal(state.sent.length,0);
  stopGate.reject(new Error('cancel failed'));await assert.rejects(stopping,/cancel failed/);assert.equal(composer.phase(),'running');assert.equal(state.text,'  hello  ');
  state.stopGate=null;await composer.stop();assert.equal(composer.phase(),'ready');assert.equal(state.stops,2);
});
test('a task completing while cancellation is pending returns to the actual idle state',async()=>{
  const stopGate=deferred(),{state,composer}=fixture({running:true,stopGate});const stopping=composer.stop();
  state.running=false;assert.equal(composer.phase(),'stopping');stopGate.resolve();await stopping;
  assert.equal(composer.phase(),'ready');
});
