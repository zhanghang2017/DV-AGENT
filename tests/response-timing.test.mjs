import test from 'node:test';
import assert from 'node:assert/strict';
import {createResponseTimer,responseTimingLabel,formatResponseTime} from '../src/ui/response-timing.js';

test('duration formatting carries rounded seconds and preserves terminal states',()=>{
  assert.equal(formatResponseTime(0),'0.0 秒');
  assert.equal(formatResponseTime(12345),'12.3 秒');
  assert.equal(formatResponseTime(59999),'1 分 0.0 秒');
  assert.equal(formatResponseTime(72345),'1 分 12.3 秒');
  assert.equal(formatResponseTime(12345,true),'12 秒');
  assert.equal(responseTimingLabel(undefined),'');
  assert.equal(responseTimingLabel({elapsedMs:Infinity}),'');
  for(const [status,label] of [['waiting_permission','等待授权'],['cancelled','已停止'],['failed','失败'],['interrupted','已中断']])
    assert.equal(responseTimingLabel({elapsedMs:12345,status}),`回答用时 12.3 秒 · ${label}`);
});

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
