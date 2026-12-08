const duration=value=>Number.isFinite(value)?`${(value/1000).toFixed(2)} 秒`:'未记录';
export function traceTiming(trace){
  if(trace.source==='system_preload')return ' · 系统预加载（不计入模型工具调用）';
  const states={succeeded:'调用结束',failed:'调用失败',timeout:'超时、结果未知',cancelled:'已取消',interrupted:'已中断',running:'执行中'};
  const label=trace.reportedError?'调用失败（MCP 报告错误）':states[trace.invocationStatus]??trace.status;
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
    const summary=document.createElement('summary');summary.textContent=execution.stopReason==='budget_exhausted'?'执行预算已用尽 · 任务进度':'任务进度与耗时';
    const content=document.createElement('div');content.className='execution-content';
    const line=text=>{const p=document.createElement('p');p.textContent=text;content.append(p);};
    if(execution.metrics){
      const m=execution.metrics;
      const cacheInfo=Number.isFinite(m.cachedTokens)&&Number.isFinite(m.promptTokens)&&m.promptTokens>0?`；前缀缓存命中 ${Math.min(100,Math.round((m.cachedTokens/m.promptTokens)*100))}%（${m.cachedTokens}/${m.promptTokens} tokens）`:'';
      line(`模型请求 ${m.modelRequests} 次 · ${duration(m.modelMs)}${cacheInfo}；工具执行 ${m.toolCalls} 次 · ${duration(m.toolMs)}${Number.isFinite(m.systemPreloads)?'；系统预加载 '+m.systemPreloads+' 次':''}；授权等待 ${duration(m.authorizationMs)}（单独统计）`);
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

export function createExecutionLimits(root,save){
  const form=document.createElement('form');form.className='execution-limits config-card';
  form.innerHTML='<h3>任务执行预算</h3><div class="execution-limits-fields"><label title="有效执行时限，单位为分钟；0 为不限时，授权等待不计时"><span>时限（分钟）</span><input name="minutes" type="number" min="0" max="10080" step="0.001" required></label><label title="单轮任务的模型请求次数上限"><span>请求上限</span><input name="requests" type="number" min="1" max="10000" step="1" required></label><label title="工具清理阈值，单位为 Tokens；0 关闭清理"><span>清理阈值</span><input name="clearTrigger" type="number" min="0" max="1000000" step="1000" required></label><label title="清理时保留最近的工具结果数量"><span>保留工具数</span><input name="clearKeep" type="number" min="0" max="50" step="1" required></label><label title="每次最少清理的 Tokens 数量"><span>最少清理量</span><input name="clearMin" type="number" min="1000" max="500000" step="1000" required></label><button type="submit">保存执行预算</button></div><p>时限 0 为不限时；清理量单位为 Tokens，阈值 0 关闭。授权等待不计时，修改下一轮生效。</p>';
  root.prepend(form);
  let signature='',saving=false;
  form.onsubmit=async event=>{
    event.preventDefault();if(saving)return;saving=true;const button=form.querySelector('button');button.disabled=true;
    try{
      await save({
        maxActiveMs:Math.round(Number(form.elements.minutes.value)*60000),
        maxModelRequests:Number(form.elements.requests.value),
        toolClearTriggerTokens:Number(form.elements.clearTrigger.value),
        toolClearKeepRecent:Number(form.elements.clearKeep.value),
        toolClearMinTokens:Number(form.elements.clearMin.value)
      });
    }catch{}finally{saving=false;button.disabled=false;}
  };
  return limits=>{
    const value=limits??{maxActiveMs:900000,maxModelRequests:100};
    const normalized={
      maxActiveMs:value.maxActiveMs??900000,
      maxModelRequests:value.maxModelRequests??100,
      toolClearTriggerTokens:value.toolClearTriggerTokens??72000,
      toolClearKeepRecent:value.toolClearKeepRecent??4,
      toolClearMinTokens:value.toolClearMinTokens??16000
    };
    const next=JSON.stringify(normalized);
    if(signature===next)return;
    signature=next;
    form.elements.minutes.value=normalized.maxActiveMs/60000;
    form.elements.requests.value=normalized.maxModelRequests;
    form.elements.clearTrigger.value=normalized.toolClearTriggerTokens;
    form.elements.clearKeep.value=normalized.toolClearKeepRecent;
    form.elements.clearMin.value=normalized.toolClearMinTokens;
  };
}
