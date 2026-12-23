const duration=value=>Number.isFinite(value)?`${(value/1000).toFixed(2)} 秒`:'未记录';
export function traceTiming(trace){
  if(trace.source==='system_preload')return ' · 系统预加载（不计入模型工具调用）';
  const states={succeeded:'调用结束',failed:'调用失败',timeout:'超时、结果未知',cancelled:'已取消',interrupted:'已中断',circuit_broken:'已熔断（重复失败已拦截）',running:'执行中'};
  const webStatus={blocked:'访问受限',rate_limited:'访问频率受限',empty:'无可用内容',needs_render:'页面需要渲染',failed:'读取失败'};
  const label=(Object.hasOwn(webStatus,trace.contentStatus)?webStatus[trace.contentStatus]:undefined)??(trace.invocationStatus==='timeout'&&trace.resultState==='none'?'执行超时，未产生副作用':
    trace.invocationStatus==='timeout'&&trace.resultState==='applied'?'执行超时，产物已写入':
    trace.reportedError?'调用失败（工具返回错误）':states[trace.invocationStatus]??trace.status);
  return ` · ${label} · ${duration(trace.durationMs)}${trace.repeatWarning?' · 相同请求已三次失败':''}`;
}
export function requestDiagnostics(request){
  const parts=[];
  if(Number.isFinite(request.inputTextTokensEstimate))parts.push(`输入文本约 ${request.inputTextTokensEstimate} tokens`);
  if(Number.isFinite(request.cachedTokens)&&Number.isFinite(request.promptTokens)&&request.promptTokens>0){
    const pct=Math.min(100,Math.round((request.cachedTokens/request.promptTokens)*100));
    parts.push(`缓存命中 ${request.cachedTokens}/${request.promptTokens} (${pct}%)`);
  }else if(Number.isFinite(request.promptTokens)&&request.promptTokens>0){
    parts.push(`实际输入 ${request.promptTokens} tokens`);
  }
  if(Number.isFinite(request.inputImageCount))parts.push(`图片 ${request.inputImageCount} 张`);
  if(Number.isFinite(request.outputToolCount))parts.push(`发出工具 ${request.outputToolCount} 次${request.outputToolNames?.length?'（'+request.outputToolNames.join('、')+'）':''}`);
  return parts.length?' · '+parts.join(' · '):'';
}
export function createExecutionView(root){
  let signature='';
  return execution=>{
    const next=JSON.stringify(execution??null);
    if(next===signature)return;
    signature=next;root.hidden=!execution?.metrics&&!execution?.taskState;
    if(root.hidden)return;
    const summary=document.createElement('summary');summary.textContent=execution.stopReason==='budget_soft_land'&&execution.status!=='succeeded'?'阶段结束，尚未完成，可继续':execution.stopReason==='budget_exhausted'?'执行预算已用尽 · 任务进度':'任务进度与耗时';
    const content=document.createElement('div');content.className='execution-content';
    const line=text=>{const p=document.createElement('p');p.textContent=text;content.append(p);};
    for(const reason of new Set([execution.settleReason,execution.outcomeReason]))if(reason)line(reason);
    if(execution.metrics){
      const m=execution.metrics;
      const cacheInfo=Number.isFinite(m.cachedTokens)&&Number.isFinite(m.promptTokens)&&m.promptTokens>0?`；前缀缓存命中 ${Math.min(100,Math.round((m.cachedTokens/m.promptTokens)*100))}%（${m.cachedTokens}/${m.promptTokens} tokens）`:'';
      line(`模型请求 ${m.modelRequests} 次 · ${duration(m.modelMs)}${cacheInfo}；工具执行 ${m.toolCalls} 次 · ${duration(m.toolMs)}${Number.isFinite(m.systemPreloads)?'；系统预加载 '+m.systemPreloads+' 次':''}；授权等待 ${duration(m.authorizationMs)}（单独统计）`);
      if(execution.descendantMetrics){
        const d=execution.descendantMetrics;
        line(`主任务请求 ${m.modelRequests??0} 次；子任务累计请求 ${d.modelRequests??0} 次；合计 ${(m.modelRequests??0)+(d.modelRequests??0)} 次`);
        line(`任务树累计调用耗时：模型 ${duration((m.modelMs??0)+(d.modelMs??0))}；工具 ${duration((m.toolMs??0)+(d.toolMs??0))}（并行耗时分别累加）`);
      }
    }
    const notes=execution.taskState;
    line('任务笔记由模型记录，结论需要结合工具结果核对。');
    for(const [key,label] of [['goal','目标'],['currentStep','当前步骤'],['completed','已完成'],['pending','待处理'],['blockers','阻塞项'],['references','工具调用引用']]){
      const value=notes?.[key];if(value?.length)line(`${label}：${Array.isArray(value)?value.join('；'):value}`);
    }
    if(execution.modelRequests?.length){
      const list=document.createElement('details'),title=document.createElement('summary');title.textContent='模型请求记录';list.append(title);
      for(const request of execution.modelRequests){const p=document.createElement('p');p.textContent=`${request.id} · ${request.invocationStatus} · ${duration(request.durationMs)} · ${request.startedAt?new Date(request.startedAt).toLocaleTimeString():'未记录'}${request.errorCode?' · '+request.errorCode:''}${requestDiagnostics(request)}`;list.append(p);}content.append(list);
    }
    root.replaceChildren(summary,content);
  };
}
