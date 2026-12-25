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
