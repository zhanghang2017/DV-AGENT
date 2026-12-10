import {escapeHTML as esc} from './html.js';
import {icon} from './icons.js';

const NODE_LABELS={
  qa_node:'只读问答',
  planner_node:'规划中',
  await_confirm:'等待确认',
  executor_node:'分步执行',
  replanner_node:'重规划',
  verify_node:'质量验收',
  visual_verify_node:'视觉验收',
  finalize_node:'总结收尾'
};

function todoStatusIcon(status){
  if(status==='done'){
    return '<svg class="todo-status-icon" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="#347e68"/><path d="m5 8.2 2 2 4-4.2" fill="none" stroke="#fff" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  }
  if(status==='in_progress'){
    return '<svg class="todo-status-icon is-spinning" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6" fill="none" stroke="#d5e6dc" stroke-width="1.8"/><path d="M14 8a6 6 0 0 0-6-6" fill="none" stroke="#347e68" stroke-width="1.8" stroke-linecap="round"/></svg>';
  }
  if(status==='failed'){
    return '<svg class="todo-status-icon" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="#c53939"/><path d="m5.5 5.5 5 5m0-5-5 5" fill="none" stroke="#fff" stroke-width="1.5" stroke-linecap="round"/></svg>';
  }
  return '<svg class="todo-status-icon" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6" fill="none" stroke="#b8c0bb" stroke-width="1.5"/></svg>';
}

function workerStatusIcon(status){
  if(status==='running'){
    return '<svg class="worker-status-icon is-spinning" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6" fill="none" stroke="#d5e6dc" stroke-width="1.8"/><path d="M14 8a6 6 0 0 0-6-6" fill="none" stroke="#347e68" stroke-width="1.8" stroke-linecap="round"/></svg>';
  }
  if(status==='succeeded'){
    return '<svg class="worker-status-icon" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="#347e68"/><path d="m5 8.2 2 2 4-4.2" fill="none" stroke="#fff" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  }
  if(status==='failed'){
    return '<svg class="worker-status-icon" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="7" fill="#c53939"/><path d="m5.5 5.5 5 5m0-5-5 5" fill="none" stroke="#fff" stroke-width="1.5" stroke-linecap="round"/></svg>';
  }
  return '<svg class="worker-status-icon" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="5.5" fill="none" stroke="#9aa49e" stroke-width="1.4" stroke-dasharray="2.5 2.5"/></svg>';
}

function formatDuration(ms){
  if(!Number.isFinite(ms)||ms<0)return '';
  if(ms<1000)return `${Math.round(ms)}ms`;
  return `${(ms/1000).toFixed(1)}s`;
}

export function renderTodoPanelHTML({run,active,collapsed=false}){
  const todos=Array.isArray(run?.todos)?run.todos:[];
  const plan=run?.plan;
  const nodeLabel=active&&run?.graphNode&&NODE_LABELS[run.graphNode]?NODE_LABELS[run.graphNode]:'';
  const isPendingConfirm=plan?.status==='pending';
  if(!todos.length&&!isPendingConfirm&&!nodeLabel)return {visible:false,html:'',collapsed:false,statusOnly:false};
  if(!todos.length&&!isPendingConfirm&&nodeLabel){
    return {
      visible:true,
      html:`<div class="todo-status-line">${todoStatusIcon('in_progress')}<span class="todo-status-text">${esc(nodeLabel)}…</span></div>`,
      collapsed:false,
      statusOnly:true
    };
  }
  const hasBody=todos.length>0||!!plan?.summary||isPendingConfirm;
  const isCollapsed=!isPendingConfirm&&hasBody&&collapsed;
  const doneCount=todos.filter(t=>t.status==='done').length;
  const title=isPendingConfirm?'待确认执行计划':'任务清单';
  const countHTML=todos.length?`<span class="todo-count">${doneCount}/${todos.length}</span>`:'';
  const activeTodo=todos.find(t=>t.status==='in_progress')??todos.find(t=>t.status==='pending');
  const previewHTML=isCollapsed&&activeTodo?`<span class="todo-collapsed-preview">· ${esc(activeTodo.title||'')}</span>`:'';
  const nodeBadgeHTML=nodeLabel?`<span class="todo-node-badge">${esc(nodeLabel)}</span>`:'';
  const chevronHTML=hasBody&&!isPendingConfirm?`<span class="todo-chevron">${icon('chevronDown')}</span>`:'';
  const headerInner=`<span class="todo-header-main">${icon('listChecks')}<span class="todo-header-title">${esc(title)}</span>${countHTML}${previewHTML}</span><span class="todo-header-right">${nodeBadgeHTML}${chevronHTML}</span>`;
  const headerHTML=hasBody&&!isPendingConfirm
    ?`<button type="button" class="todo-header todo-toggle" data-todo-toggle="1" aria-expanded="${String(!isCollapsed)}">${headerInner}</button>`
    :`<div class="todo-header">${headerInner}</div>`;
  if(isCollapsed)return {visible:true,html:headerHTML,collapsed:true,statusOnly:false};
  const summaryHTML=plan?.summary?`<p class="todo-summary">${esc(plan.summary)}</p>`:'';
  const listHTML=todos.length?`<ul class="todo-list">${todos.map(t=>{
    const status=t.status||'pending';
    return `<li class="todo-item" data-status="${esc(status)}">${todoStatusIcon(status)}<span class="todo-text">${esc(t.title||'')}</span></li>`;
  }).join('')}</ul>`:'';
  const actionsHTML=isPendingConfirm&&active?`<div class="plan-actions"><button type="button" data-plan-reject="${esc(active.runId)}">取消</button><button type="button" class="primary" data-plan-approve="${esc(active.runId)}">开始执行</button></div>`:'';
  return {visible:true,html:`${headerHTML}${summaryHTML}${listHTML}${actionsHTML}`,collapsed:false,statusOnly:false};
}

export function renderWorkerPanelHTML({run,expanded=false}){
  const workers=Array.isArray(run?.workers)?run.workers:[];
  if(!workers.length)return {visible:false,html:'',expanded:false};
  const running=workers.filter(w=>w.status==='running');
  const queued=workers.filter(w=>w.status==='queued');
  const succeeded=workers.filter(w=>w.status==='succeeded');
  const failed=workers.filter(w=>w.status==='failed');
  const isRunning=running.length>0||queued.length>0;
  const headerStatus=isRunning?'running':failed.length?'failed':'succeeded';
  const title=isRunning?'子任务运行中':failed.length?'子任务已结束':'子任务已完成';
  const stats=isRunning
    ?`${running.length} 运行 · ${succeeded.length}/${workers.length}`
    :failed.length?`${succeeded.length} 成功 · ${failed.length} 失败`:`${succeeded.length}/${workers.length} 成功`;
  const activePreview=isRunning&&!expanded&&running.length
    ?`<span class="worker-collapsed-preview">· ${esc(running.slice(0,2).map(w=>w.id).join(', '))}${running.length>2?` +${running.length-2}`:''}</span>`
    :'';
  const maxDuration=workers.reduce((acc,w)=>Number.isFinite(w.durationMs)&&w.durationMs>acc?w.durationMs:acc,0);
  const durationText=maxDuration>0?`<span class="worker-total-duration">${esc(formatDuration(maxDuration))}</span>`:'';
  const toggleHTML=`<button type="button" class="worker-toggle" data-worker-toggle="1" aria-expanded="${String(!!expanded)}"><span class="worker-toggle-main">${workerStatusIcon(headerStatus)}<span class="worker-toggle-title">${esc(title)}</span><span class="worker-toggle-stats">${esc(stats)}</span>${activePreview}</span><span class="worker-toggle-right">${durationText}<span class="worker-chevron">${icon('chevronDown')}</span></span></button>`;
  if(!expanded)return {visible:true,html:toggleHTML,expanded:false};
  const itemsHTML=workers.map(w=>{
    const status=w.status||'queued';
    const statusLabels={queued:'等待调度',running:'执行中',succeeded:'已完成',failed:'失败'};
    const activity=w.activity||statusLabels[status]||'等待调度';
    const dur=formatDuration(w.durationMs);
    const meta=dur?`${activity} · ${dur}`:activity;
    const detail=w.error||w.outputPreview||'';
    const detailHTML=detail?`<div class="worker-detail${w.error?' is-error':''}">${esc(detail)}</div>`:'';
    return `<li class="worker-item" data-status="${esc(status)}"><div class="worker-item-row">${workerStatusIcon(status)}<span class="worker-id">${esc(w.id||'worker')}</span><span class="worker-prompt" title="${esc(w.prompt||'')}">${esc(w.prompt||'')}</span><span class="worker-meta">${esc(meta)}</span></div>${detailHTML}</li>`;
  }).join('');
  return {visible:true,html:`${toggleHTML}<ul class="worker-list">${itemsHTML}</ul>`,expanded:true};
}
