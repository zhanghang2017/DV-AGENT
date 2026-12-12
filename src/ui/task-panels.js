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

function iconSlotHTML(status,iconHTML){
  return `<span class="status-icon-slot" data-status="${esc(status)}">${iconHTML}</span>`;
}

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

function setSlotIcon(slot,status,renderFn){
  if(slot.dataset.status!==status||!slot.firstElementChild){
    slot.dataset.status=status;
    slot.innerHTML=renderFn(status);
  }
}

function setText(el,value){
  if(el.textContent!==value)el.textContent=value;
}

function reconcileChildren(parent,children){
  let next=parent.firstElementChild;
  for(const child of children){
    if(child!==next)parent.insertBefore(child,next);
    next=child.nextElementSibling;
  }
  while(next){const obsolete=next;next=next.nextElementSibling;obsolete.remove();}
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
      html:`<div class="todo-status-line">${iconSlotHTML('in_progress',todoStatusIcon('in_progress'))}<span class="todo-status-text">${esc(nodeLabel)}…</span></div>`,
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
    return `<li class="todo-item" data-status="${esc(status)}">${iconSlotHTML(status,todoStatusIcon(status))}<span class="todo-text">${esc(t.title||'')}</span></li>`;
  }).join('')}</ul>`:'';
  const actionsHTML=isPendingConfirm&&active?`<div class="plan-actions"><button type="button" data-plan-reject="${esc(active.runId)}">取消</button><button type="button" class="primary" data-plan-approve="${esc(active.runId)}">开始执行</button></div>`:'';
  return {visible:true,html:`${headerHTML}${summaryHTML}${listHTML}${actionsHTML}`,collapsed:false,statusOnly:false};
}

export function patchTodoPanel(panel,{run,active,collapsed=false}){
  const doc=panel.ownerDocument||document;
  const todos=Array.isArray(run?.todos)?run.todos:[];
  const plan=run?.plan;
  const nodeLabel=active&&run?.graphNode&&NODE_LABELS[run.graphNode]?NODE_LABELS[run.graphNode]:'';
  const isPendingConfirm=plan?.status==='pending';
  if(!todos.length&&!isPendingConfirm&&!nodeLabel){
    panel.hidden=true;
    panel.dataset.collapsed='false';
    panel.dataset.statusOnly='false';
    return {visible:false,collapsed:false,statusOnly:false};
  }
  if(!todos.length&&!isPendingConfirm&&nodeLabel){
    panel.hidden=false;
    panel.dataset.collapsed='false';
    panel.dataset.statusOnly='true';
    let line=panel.firstElementChild;
    if(!line||!line.classList?.contains('todo-status-line')){
      line=doc.createElement('div');
      line.className='todo-status-line';
      const slot=doc.createElement('span');
      slot.className='status-icon-slot';
      const text=doc.createElement('span');
      text.className='todo-status-text';
      line.append(slot,text);
      panel.replaceChildren(line);
    }
    setSlotIcon(line.children[0],'in_progress',todoStatusIcon);
    setText(line.children[1],`${nodeLabel}…`);
    return {visible:true,collapsed:false,statusOnly:true};
  }
  const hasBody=todos.length>0||!!plan?.summary||isPendingConfirm;
  const isCollapsed=!isPendingConfirm&&hasBody&&collapsed;
  const doneCount=todos.filter(t=>t.status==='done').length;
  const title=isPendingConfirm?'待确认执行计划':'任务清单';
  const activeTodo=todos.find(t=>t.status==='in_progress')??todos.find(t=>t.status==='pending');
  const previewText=isCollapsed&&activeTodo?`· ${activeTodo.title||''}`:'';
  panel.hidden=false;
  panel.dataset.collapsed=String(isCollapsed);
  panel.dataset.statusOnly='false';

  const wantToggle=hasBody&&!isPendingConfirm;
  const wantTag=wantToggle?'BUTTON':'DIV';
  let header=panel.querySelector(':scope > .todo-header');
  if(!header||header.tagName?.toUpperCase()!==wantTag){
    header=doc.createElement(wantToggle?'button':'div');
    if(wantToggle){
      header.type='button';
      header.className='todo-header todo-toggle';
      header.dataset.todoToggle='1';
    }else{
      header.className='todo-header';
    }
    header.innerHTML=`<span class="todo-header-main">${icon('listChecks')}<span class="todo-header-title"></span><span class="todo-count"></span><span class="todo-collapsed-preview"></span></span><span class="todo-header-right"><span class="todo-node-badge"></span><span class="todo-chevron">${icon('chevronDown')}</span></span>`;
  }
  if(wantToggle)header.setAttribute('aria-expanded',String(!isCollapsed));
  const hMain=header.children[0],hRight=header.children[1];
  setText(hMain.children[1],title);
  const countEl=hMain.children[2];
  countEl.hidden=!todos.length;
  setText(countEl,todos.length?`${doneCount}/${todos.length}`:'');
  const previewEl=hMain.children[3];
  previewEl.hidden=!previewText;
  setText(previewEl,previewText);
  const badgeEl=hRight.children[0];
  badgeEl.hidden=!nodeLabel;
  setText(badgeEl,nodeLabel);
  const chevEl=hRight.children[1];
  chevEl.hidden=!wantToggle;

  const children=[header];
  if(!isCollapsed){
    if(plan?.summary){
      let summaryEl=panel.querySelector(':scope > .todo-summary');
      if(!summaryEl){summaryEl=doc.createElement('p');summaryEl.className='todo-summary';}
      setText(summaryEl,plan.summary);
      children.push(summaryEl);
    }
    if(todos.length){
      let list=panel.querySelector(':scope > .todo-list');
      if(!list){list=doc.createElement('ul');list.className='todo-list';}
      const prevScroll=list.scrollTop;
      const existing=new Map();
      for(const li of Array.from(list.children)){
        if(li.dataset?.todoKey)existing.set(li.dataset.todoKey,li);
      }
      const liNodes=todos.map((t,idx)=>{
        const key=String(t.id??idx);
        const status=t.status||'pending';
        let li=existing.get(key);
        if(!li){
          li=doc.createElement('li');
          li.className='todo-item';
          li.dataset.todoKey=key;
          const slot=doc.createElement('span');
          slot.className='status-icon-slot';
          const text=doc.createElement('span');
          text.className='todo-text';
          li.append(slot,text);
        }
        li.dataset.status=status;
        setSlotIcon(li.children[0],status,todoStatusIcon);
        setText(li.children[1],t.title||'');
        return li;
      });
      reconcileChildren(list,liNodes);
      list.scrollTop=prevScroll;
      children.push(list);
    }
    if(isPendingConfirm&&active){
      let actions=panel.querySelector(':scope > .plan-actions');
      if(!actions){
        actions=doc.createElement('div');
        actions.className='plan-actions';
        actions.innerHTML='<button type="button">取消</button><button type="button" class="primary">开始执行</button>';
      }
      actions.children[0].dataset.planReject=active.runId;
      actions.children[1].dataset.planApprove=active.runId;
      children.push(actions);
    }
  }
  reconcileChildren(panel,children);
  return {visible:true,collapsed:isCollapsed,statusOnly:false};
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
  const toggleHTML=`<button type="button" class="worker-toggle" data-worker-toggle="1" aria-expanded="${String(!!expanded)}"><span class="worker-toggle-main">${iconSlotHTML(headerStatus,workerStatusIcon(headerStatus))}<span class="worker-toggle-title">${esc(title)}</span><span class="worker-toggle-stats">${esc(stats)}</span>${activePreview}</span><span class="worker-toggle-right">${durationText}<span class="worker-chevron">${icon('chevronDown')}</span></span></button>`;
  if(!expanded)return {visible:true,html:toggleHTML,expanded:false};
  const itemsHTML=workers.map(w=>{
    const status=w.status||'queued';
    const statusLabels={queued:'等待调度',running:'执行中',succeeded:'已完成',failed:'失败'};
    const activity=w.activity||statusLabels[status]||'等待调度';
    const dur=formatDuration(w.durationMs);
    const meta=dur?`${activity} · ${dur}`:activity;
    const detail=w.error||w.outputPreview||'';
    const detailHTML=detail?`<div class="worker-detail${w.error?' is-error':''}">${esc(detail)}</div>`:'';
    return `<li class="worker-item" data-status="${esc(status)}"><div class="worker-item-row">${iconSlotHTML(status,workerStatusIcon(status))}<span class="worker-id">${esc(w.id||'worker')}</span><span class="worker-prompt" title="${esc(w.prompt||'')}">${esc(w.prompt||'')}</span><span class="worker-meta">${esc(meta)}</span></div>${detailHTML}</li>`;
  }).join('');
  return {visible:true,html:`${toggleHTML}<ul class="worker-list">${itemsHTML}</ul>`,expanded:true};
}

export function patchWorkerPanel(panel,{run,expanded=false}){
  const doc=panel.ownerDocument||document;
  const workers=Array.isArray(run?.workers)?run.workers:[];
  if(!workers.length){
    panel.hidden=true;
    panel.dataset.expanded='false';
    return {visible:false,expanded:false};
  }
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
  const activePreviewText=isRunning&&!expanded&&running.length
    ?`· ${running.slice(0,2).map(w=>w.id).join(', ')}${running.length>2?` +${running.length-2}`:''}`
    :'';
  const maxDuration=workers.reduce((acc,w)=>Number.isFinite(w.durationMs)&&w.durationMs>acc?w.durationMs:acc,0);
  const durationText=maxDuration>0?formatDuration(maxDuration):'';

  panel.hidden=false;
  panel.dataset.expanded=String(!!expanded);

  let toggle=panel.querySelector(':scope > .worker-toggle');
  if(!toggle){
    toggle=doc.createElement('button');
    toggle.type='button';
    toggle.className='worker-toggle';
    toggle.dataset.workerToggle='1';
    toggle.innerHTML=`<span class="worker-toggle-main"><span class="status-icon-slot"></span><span class="worker-toggle-title"></span><span class="worker-toggle-stats"></span><span class="worker-collapsed-preview"></span></span><span class="worker-toggle-right"><span class="worker-total-duration"></span><span class="worker-chevron">${icon('chevronDown')}</span></span>`;
  }
  toggle.setAttribute('aria-expanded',String(!!expanded));
  const tMain=toggle.children[0],tRight=toggle.children[1];
  setSlotIcon(tMain.children[0],headerStatus,workerStatusIcon);
  setText(tMain.children[1],title);
  setText(tMain.children[2],stats);
  const previewEl=tMain.children[3];
  previewEl.hidden=!activePreviewText;
  setText(previewEl,activePreviewText);
  const durEl=tRight.children[0];
  durEl.hidden=!durationText;
  setText(durEl,durationText);

  const children=[toggle];
  if(expanded){
    let list=panel.querySelector(':scope > .worker-list');
    if(!list){list=doc.createElement('ul');list.className='worker-list';}
    const prevScroll=list.scrollTop;
    const existing=new Map();
    for(const li of Array.from(list.children)){
      if(li.dataset?.workerKey)existing.set(li.dataset.workerKey,li);
    }
    const statusLabels={queued:'等待调度',running:'执行中',succeeded:'已完成',failed:'失败'};
    const liNodes=workers.map((w,idx)=>{
      const key=String(w.id??idx);
      const status=w.status||'queued';
      const activity=w.activity||statusLabels[status]||'等待调度';
      const dur=formatDuration(w.durationMs);
      const meta=dur?`${activity} · ${dur}`:activity;
      const detail=w.error||w.outputPreview||'';
      let li=existing.get(key);
      if(!li){
        li=doc.createElement('li');
        li.className='worker-item';
        li.dataset.workerKey=key;
        li.innerHTML='<div class="worker-item-row"><span class="status-icon-slot"></span><span class="worker-id"></span><span class="worker-prompt"></span><span class="worker-meta"></span></div><div class="worker-detail"></div>';
      }
      li.dataset.status=status;
      const row=li.children[0],detailEl=li.children[1];
      setSlotIcon(row.children[0],status,workerStatusIcon);
      setText(row.children[1],w.id||'worker');
      const promptEl=row.children[2];
      const promptText=w.prompt||'';
      if(promptEl.title!==promptText)promptEl.title=promptText;
      setText(promptEl,promptText);
      setText(row.children[3],meta);
      detailEl.hidden=!detail;
      detailEl.className=w.error?'worker-detail is-error':'worker-detail';
      setText(detailEl,detail);
      return li;
    });
    reconcileChildren(list,liNodes);
    list.scrollTop=prevScroll;
    children.push(list);
  }
  reconcileChildren(panel,children);
  return {visible:true,expanded:!!expanded};
}
