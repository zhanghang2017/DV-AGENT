import test from 'node:test';
import assert from 'node:assert/strict';
import {traceTiming,requestDiagnostics,createExecutionView} from '../src/ui/execution-view.js';

test('execution view separates own requests from descendants and preserves historical totals',()=>{
  const previous=globalThis.document;
  const element=()=>({children:[],append(...nodes){this.children.push(...nodes);},replaceChildren(...nodes){this.children=nodes;}});
  globalThis.document={createElement:element};
  try{
    const root=element(),render=createExecutionView(root);
    const old={status:'succeeded',metrics:{modelRequests:20,modelMs:1000,toolCalls:2,toolMs:500}};
    render(old);
    const lines=()=>root.children[1].children.map(p=>p.textContent??'').join('\n');
    assert.match(lines(),/模型请求 20 次/);
    assert.doesNotMatch(lines(),/主任务请求|子任务累计请求/);
    render({...old,metrics:{...old.metrics,modelRequests:4},descendantMetrics:{modelRequests:16,modelMs:3000,toolMs:500}});
    assert.match(lines(),/主任务请求 4 次；子任务累计请求 16 次；合计 20 次/);
    assert.match(lines(),/任务树累计调用耗时：模型 4.00 秒；工具 1.00 秒/);
    render({...old,descendantMetrics:{}});
    assert.match(lines(),/子任务累计请求 0 次；合计 20 次/);
  }finally{
    if(previous===undefined)delete globalThis.document;else globalThis.document=previous;
  }
});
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
