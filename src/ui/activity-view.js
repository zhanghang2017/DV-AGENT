const TOOL_OPERATIONS={
  web_search:{current:'正在搜索网页',done:'已搜索网页',count:n=>`已搜索网页 ${n} 次`},
  web_fetch:{current:'正在读取网页',done:'已读取网页',count:n=>`已读取网页 ${n} 次`},
  browser_read:{current:'正在读取网页',done:'已读取网页',count:n=>`已读取网页 ${n} 次`},
  browser_snapshot:{current:'正在读取网页',done:'已读取网页',count:n=>`已读取网页 ${n} 次`},
  browser_open:{current:'正在打开网页',done:'已打开网页'},
  browser_navigate:{current:'正在打开网页',done:'已打开网页'},
  browser_screenshot:{current:'正在截取网页',done:'已截取网页'},
  browser_take_screenshot:{current:'正在截取网页',done:'已截取网页'},
  browser_tabs:{current:'正在切换标签页',done:'已操作标签页'},
  browser_close:{current:'正在关闭标签页',done:'已关闭标签页'},
  parallel_tasks:{current:'子任务执行中',done:'子任务已返回'},
  todo_update:{current:'正在更新任务清单',done:'已更新任务清单'},
  artifact_write:{current:'正在写入文件',done:'已写入文件'},
  artifact_edit:{current:'正在修改文件',done:'已修改文件'},
  artifact_submit:{current:'正在提交产物',done:'已提交产物'},
  workspace_exec:{current:'正在运行代码',done:'已运行代码'}
};
const UNKNOWN_TOOL={current:'正在调用工具',done:'工具调用已完成'};
const OUTCOMES={blocked:'访问受限',rate_limited:'访问频率受限',empty:'无可用内容',failed:'失败',timeout:'超时',cancelled:'已取消',interrupted:'已中断',circuit_broken:'已熔断'};
const LEGACY_OUTCOMES={'调用结束':'succeeded','调用失败':'failed',失败:'failed',超时:'timeout',已取消:'cancelled',已停止:'cancelled',已中断:'interrupted'};

export function toolOperation(name){
  return Object.hasOwn(TOOL_OPERATIONS,name)?TOOL_OPERATIONS[name]:UNKNOWN_TOOL;
}

export function traceStatus(trace){
  if(trace.contentStatus==='blocked')return 'blocked';
  if(trace.contentStatus==='rate_limited')return 'rate_limited';
  if(trace.contentStatus==='empty')return 'empty';
  if(trace.contentStatus==='failed')return 'failed';
  if(trace.reportedError&&(!trace.invocationStatus||trace.invocationStatus==='succeeded'))return 'failed';
  return trace.invocationStatus??(trace.status==='执行中'?'running':Object.hasOwn(LEGACY_OUTCOMES,trace.status)?LEGACY_OUTCOMES[trace.status]:'');
}

export function recentToolActivity(traces){
  const groups=[];
  const ordered=[...traces].sort((a,b)=>(a.endedAt??a.startedAt??0)-(b.endedAt??b.startedAt??0));
  for(const trace of ordered){
    if(trace.source==='system_preload')continue;
    const status=traceStatus(trace);
    if(status!=='succeeded'&&!Object.hasOwn(OUTCOMES,status))continue;
    const operation=toolOperation(trace.name);
    const key=operation===UNKNOWN_TOOL?trace.name:operation.done;
    const previous=groups.at(-1);
    if(status==='succeeded'&&key&&previous?.key===key&&previous.status===status){
      previous.count++;
    }else{
      groups.push({id:trace.id,key,status,count:1,operation});
    }
  }
  return groups.slice(-3).map(({id,status,count,operation})=>({
    id,status,text:status==='succeeded'
      ?count>1?(operation.count?.(count)??`${operation.done} · ${count} 次`):operation.done
      :`${operation===UNKNOWN_TOOL?'工具调用':operation.current.replace(/^正在/,'').replace(/执行中$/,'')} · ${OUTCOMES[status]}`
  }));
}

export function currentModelPhase(run,committed,local,remote){
  const request=run.modelRequests?.at(-1);
  for(const stream of [local,remote]){
    if(stream?.runId!==run.runId||!stream.phase)continue;
    if(stream.messageIndex<(committed?._position??-1))continue;
    if(stream.messageIndex===committed?._position&&(committed.role==='tool'||committed.tool_calls?.length))continue;
    if(stream.modelRequestId&&(request?.id!==stream.modelRequestId||request.invocationStatus!=='running'))continue;
    if(!stream.modelRequestId&&request?.messageIndex===stream.messageIndex&&request.invocationStatus!=='running')continue;
    return stream.phase;
  }
  return '';
}
