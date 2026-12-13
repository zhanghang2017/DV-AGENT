import assert from 'node:assert/strict';
import test from 'node:test';

import {currentModelPhase,recentToolActivity} from '../src/ui/activity-view.js';

test('recent activity groups successes across the same operation and keeps adverse outcomes separate',()=>{
  const traces=[
    {id:'a',name:'web_search',invocationStatus:'succeeded',endedAt:1},
    {id:'d',name:'web_fetch',invocationStatus:'succeeded',endedAt:4},
    {id:'c',name:'browser_read',invocationStatus:'succeeded',endedAt:3},
    {id:'b',name:'web_search',invocationStatus:'succeeded',source:'system_preload',endedAt:2},
    {id:'e',name:'web_fetch',invocationStatus:'timeout',endedAt:5},
    {id:'f',name:'parallel_tasks',invocationStatus:'succeeded',endedAt:6},
    {id:'g',name:'web_search',invocationStatus:'running',startedAt:7},
  ];
  assert.deepEqual(recentToolActivity(traces),[
    {id:'c',status:'succeeded',text:'已读取网页 2 次'},
    {id:'e',status:'timeout',text:'读取网页 · 超时'},
    {id:'f',status:'succeeded',text:'子任务已返回'}
  ]);
});

test('a model phase belongs to a running request and ends when tools take over',()=>{
  const request={id:'r1',messageIndex:3,invocationStatus:'running'};
  const run={runId:'turn',modelRequests:[request]};
  const committed={role:'assistant',_position:3};
  const stream={runId:'turn',modelRequestId:'r1',messageIndex:3,phase:'tool_calls'};
  assert.equal(currentModelPhase(run,committed,stream),'tool_calls');
  assert.equal(currentModelPhase(run,{...committed,tool_calls:[{}]},stream),'');
  assert.equal(currentModelPhase(run,{role:'tool',_position:4},stream),'');
  request.invocationStatus='succeeded';
  assert.equal(currentModelPhase(run,committed,stream),'');
  run.modelRequests.push({id:'r2',messageIndex:3,invocationStatus:'running'});
  assert.equal(currentModelPhase(run,committed,stream),'');
  assert.equal(currentModelPhase(run,committed,stream,{...stream,modelRequestId:'r2',phase:'generating'}),'generating');
  assert.equal(currentModelPhase(run,committed,{...stream,runId:'another'}),'');
});
