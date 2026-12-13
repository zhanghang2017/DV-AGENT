import test from 'node:test';
import assert from 'node:assert/strict';
import {createResponseTimer} from '../src/ui/response-timing.js';

test('live display uses monotonic samples, freezes permissions and cleans intervals across chats',()=>{
  let now=0,intervals=0,stops=0,tick;
  const timer=createResponseTimer({now:()=>now,onTick:()=>{},start:callback=>{intervals++;tick=callback;return intervals;},stop:()=>{stops++;}});
  let run={runId:'r',chatId:'c',status:'running',timing:{elapsedMs:1000,sampledAt:123}};
  timer.observe(run,'c');now=2000;
  assert.equal(timer.current().elapsedMs,3000);
  timer.observe(run,'c');assert.equal(intervals,1);assert.equal(timer.current().elapsedMs,3000);
  run={...run,status:'waiting_permission',timing:{elapsedMs:3000,sampledAt:-99999}};
  timer.observe(run,'c');now=50000;
  assert.equal(timer.current().elapsedMs,3000);
  timer.observe(run,'other');assert.equal(stops,1);
  timer.observe(run,'c');assert.equal(intervals,2);
  run={...run,status:'running',timing:{elapsedMs:3000,sampledAt:1e12}};
  timer.observe(run,'c');now+=2500;assert.equal(timer.current().elapsedMs,5500);
  run={...run,status:'succeeded',timing:{elapsedMs:5500,sampledAt:1}};
  timer.observe(run,'c');assert.equal(timer.current(),null);assert.equal(stops,2);
  timer.dispose();assert.equal(stops,2);assert.equal(typeof tick,'function');
});
