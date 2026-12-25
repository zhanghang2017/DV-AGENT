import test from 'node:test';
import assert from 'node:assert/strict';
import {traceTiming} from '../src/ui/execution-view.js';

test('trace labels distinguish invocation completion from protocol errors without interpreting arbitrary values',()=>{
  assert.match(traceTiming({status:'已完成'}),/未记录/);
  assert.match(traceTiming({invocationStatus:'succeeded',durationMs:1250,value:{ok:false}}),/调用结束 · 1.25 秒/);
  assert.match(traceTiming({invocationStatus:'succeeded',reportedError:true,durationMs:1}),/工具返回错误/);
  assert.match(traceTiming({invocationStatus:'timeout',durationMs:30000}),/结果未知/);
  assert.match(traceTiming({invocationStatus:'failed',repeatWarning:true}),/三次失败/);
  assert.match(traceTiming({source:'system_preload'}),/系统预加载/);
});
