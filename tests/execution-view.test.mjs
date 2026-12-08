import test from 'node:test';
import assert from 'node:assert/strict';
import {traceTiming,requestDiagnostics} from '../src/ui/execution-view.js';
test('trace labels distinguish invocation completion from protocol errors without interpreting arbitrary values',()=>{
  assert.match(traceTiming({status:'已完成'}),/未记录/);
  assert.match(traceTiming({invocationStatus:'succeeded',durationMs:1250,value:{ok:false}}),/调用结束 · 1.25 秒/);
  assert.match(traceTiming({invocationStatus:'succeeded',reportedError:true,durationMs:1}),/MCP 报告错误/);
  assert.match(traceTiming({invocationStatus:'timeout',durationMs:30000}),/结果未知/);
  assert.match(traceTiming({invocationStatus:'failed',repeatWarning:true}),/三次失败/);
});

test('new diagnostics identify preloads and remain compatible with old request records',()=>{
  assert.match(traceTiming({source:'system_preload'}),/系统预加载/);
  assert.equal(requestDiagnostics({durationMs:50}),'');
  const text=requestDiagnostics({inputTextTokensEstimate:100,inputImageCount:2,outputToolCount:2,outputToolNames:['readA','readB']});
  assert.match(text,/100 tokens/);
  assert.match(text,/图片 2 张/);
  assert.match(text,/readA、readB/);
  assert.match(requestDiagnostics({outputToolCount:0}),/发出工具 0 次/);
  const cached=requestDiagnostics({inputTextTokensEstimate:50000,promptTokens:52000,cachedTokens:39000,inputImageCount:1});
  assert.match(cached,/缓存命中 39000\/52000 \(75%\)/);
  assert.match(requestDiagnostics({promptTokens:1200}),/实际输入 1200 tokens/);
});
