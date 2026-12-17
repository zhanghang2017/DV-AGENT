import {icon} from './icons.js';
import {toolOperation} from './activity-view.js';

const NODE_LABELS={
  qa_node:'只读问答',
  craft_node:'执行中',
  planner_node:'规划中',
  await_confirm:'等待确认',
  executor_node:'分步执行',
  replanner_node:'重规划',
  verify_node:'质量验收',
  visual_verify_node:'视觉验收',
  finalize_node:'总结收尾'
};

export function taskPhaseLabel(node){
  return Object.hasOwn(NODE_LABELS,node)?NODE_LABELS[node]:'';
}

const TODO_STATES={pending:'待办',in_progress:'进行中',done:'已完成',skipped:'已跳过',failed:'失败'};
const WORKER_STATES={queued:'等待调度',running:'执行中',succeeded:'已完成',failed:'失败',cancelled:'已取消'};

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

function formatDuration(ms){
  if(!Number.isFinite(ms)||ms<0)return '';
  if(ms<1000)return `${Math.round(ms)}ms`;
  if(ms>=60000){
    const seconds=Math.floor(ms/1000);
    return `${Math.floor(seconds/60)}m ${seconds%60}s`;
  }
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

export function patchTodoPanel(panel,{run,collapsed=false}){
  const doc=panel.ownerDocument||document;
  const todos=Array.isArray(run?.todos)?run.todos:[];
  const plan=run?.plan;
  const nodeLabel=taskPhaseLabel(run?.graphNode);
  const isPendingConfirm=plan?.status==='pending';
  if(!todos.length&&!isPendingConfirm&&!nodeLabel){
    panel.hidden=true;
    panel.replaceChildren();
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
    if(Array.isArray(plan?.researchOrigins)&&plan.researchOrigins.length){
      let sites=panel.querySelector(':scope > .research-origins');
      if(!sites){sites=doc.createElement('p');sites.className='research-origins';}
      setText(sites,`调研来源 · ${plan.researchOrigins.join(' · ')}`);
      children.push(sites);
      const pages=new Map();
      for(const source of Object.values(run.researchEvidence??{})){
        const url=source.url.split('#')[0];
        if(!pages.has(url))pages.set(url,new Set());
        pages.get(url).add(source.excerpt.trim().replace(/\s+/g,' '));
      }
      if(pages.size){
        const details=panel.querySelector(':scope > .research-pages')??doc.createElement('details');
        details.className='research-pages';
        const summary=doc.createElement('summary');
        summary.textContent='已读取 '+pages.size+' 个页面';
        const rows=[summary];
        for(const [url,variants] of pages){
          const row=doc.createElement('p');
          row.textContent=url+(variants.size>1?' · 内容有变化，待核对':'')+'\n'+[...variants].map(v=>v.slice(0,160)).join('\n');
          rows.push(row);
        }
        details.replaceChildren(...rows);
        children.push(details);
      }
    }
    if(todos.length){
      let list=panel.querySelector(':scope > .todo-list');
      if(!list){list=doc.createElement('ul');list.className='todo-list';}
      const existing=new Map();
      for(const li of Array.from(list.children)){
        if(li.dataset?.todoKey)existing.set(li.dataset.todoKey,li);
      }
      const liNodes=todos.map((t,idx)=>{
        const key=String(t.id??idx);
        const status=Object.hasOwn(TODO_STATES,t.status)?t.status:'pending';
        let li=existing.get(key);
        if(!li){
          li=doc.createElement('li');
          li.className='todo-item';
          li.dataset.todoKey=key;
          const slot=doc.createElement('span');
          slot.className='status-icon-slot';
          slot.setAttribute('role','img');
          const text=doc.createElement('span');
          text.className='todo-text';
          li.append(slot,text);
        }
        li.dataset.status=status;
        if(li.children[0].dataset.status!==status)li.children[0].setAttribute('aria-label',TODO_STATES[status]);
        setSlotIcon(li.children[0],status,todoStatusIcon);
        setText(li.children[1],t.title||'');
        li.children[1].title=t.title||'';
        return li;
      });
      reconcileChildren(list,liNodes);
      children.push(list);
    }
    if(isPendingConfirm){
      let feedbackWrap=panel.querySelector(':scope > .plan-feedback-wrap');
      if(!feedbackWrap){
        feedbackWrap=doc.createElement('div');
        feedbackWrap.className='plan-feedback-wrap';
        feedbackWrap.innerHTML='<textarea class="plan-feedback" rows="2" aria-label="补充要求或修改意见" placeholder="补充要求或修改意见（可选）…"></textarea>';
      }
      const feedbackInput=feedbackWrap.firstElementChild;
      const planKey=`${run.runId}:${plan?.revision??''}`;
      if(feedbackInput.dataset.planFeedback!==planKey){
        feedbackInput.value='';
        feedbackInput.dataset.planFeedback=planKey;
      }
      children.push(feedbackWrap);
      let actions=panel.querySelector(':scope > .plan-actions');
      if(!actions){
        actions=doc.createElement('div');
        actions.className='plan-actions';
        actions.innerHTML='<button type="button">取消</button><button type="button" class="primary">开始执行</button>';
      }
      const hasFeedback=Boolean(feedbackInput.value.trim());
      setText(actions.children[0],hasFeedback?'按意见修改':'取消');
      actions.children[0].dataset.planReject=run.runId;
      actions.children[1].dataset.planApprove=run.runId;
      children.push(actions);
    }
  }
  reconcileChildren(panel,children);
  return {visible:true,collapsed:isCollapsed};
}

const WORKER_ACTIVITY_STATES={running:'执行中',succeeded:'已完成',failed:'失败',timeout:'超时',cancelled:'已取消',interrupted:'已中断',circuit_broken:'已熔断'};

function patchWorkerActivity(list,items){
  const rows=new Map(Array.from(list.children,row=>[row.dataset.activityId,row]));
  list.hidden=!items.length;
  reconcileChildren(list,items.map(item=>{
    let row=rows.get(item.id);
    if(!row){
      const doc=list.ownerDocument;
      row=doc.createElement('li');
      row.dataset.activityId=item.id;
      row.append(doc.createElement('span'),doc.createElement('span'));
    }
    const isTool=item.kind==='tool';
    const operation=isTool?toolOperation(item.label):null;
    const action=operation?.current.replace(/^正在/,'').replace(/执行中$/,'')??item.label;
    const status=Object.hasOwn(WORKER_ACTIVITY_STATES,item.status)?WORKER_ACTIVITY_STATES[item.status]:'';
    row.dataset.status=item.status;
    row.children[0].title=isTool?item.label:'';
    setText(row.children[0],action);
    setText(row.children[1],[status,formatDuration(item.durationMs)].filter(Boolean).join(' · '));
    return row;
  }));
}

export function patchWorkerPanel(panel,workers){
  const doc=panel.ownerDocument||document;
  let list=panel.firstElementChild;
  if(!list){
    list=doc.createElement('ul');
    list.className='worker-list';
    panel.append(list);
  }
  const existing=new Map();
  for(const li of Array.from(list.children)){
    if(li.dataset?.workerKey)existing.set(li.dataset.workerKey,li);
  }
  const liNodes=workers.map((w,idx)=>{
    const key=String(w.id??idx);
    const status=Object.hasOwn(WORKER_STATES,w.status)?w.status:'queued';
    const state=WORKER_STATES[status];
    const recent=Array.isArray(w.recentActivity)?w.recentActivity.slice(-5):[];
    const activeTool=recent.findLast(item=>item.kind==='tool'&&item.status==='running');
    const activity=activeTool?toolOperation(activeTool.label).current:w.activity!==state?w.activity:'';
    const dur=formatDuration(w.durationMs);
    const prompt=w.prompt||w.id||'子任务';
    let li=existing.get(key);
    if(!li){
      li=doc.createElement('li');
      li.className='worker-item';
      li.dataset.workerKey=key;
      li.innerHTML=`<details class="worker-card"><summary class="worker-card-row">
        <span class="worker-avatar">${icon('bot')}</span>
        <span class="worker-item-body"><span class="worker-prompt"></span><span class="worker-meta"></span></span>
        <span class="worker-state"><span class="status-icon-slot" aria-hidden="true">${todoStatusIcon('in_progress')}</span><span></span><span></span></span>
        <span class="worker-card-chevron">${icon('chevronRight')}</span>
      </summary><div class="worker-detail"><div class="worker-full-prompt"></div><ol class="worker-activity" aria-label="最近活动" hidden></ol><div class="worker-result"></div></div></details>`;
    }
    li.dataset.status=status;
    const [row,detail]=li.firstElementChild.children;
    const [promptEl,metaEl]=row.children[1].children;
    const [slot,stateEl,durationEl]=row.children[2].children;
    const [fullPrompt,activityList,result]=detail.children;
    slot.hidden=status!=='running';
    setText(promptEl,prompt);
    promptEl.title=prompt;
    setText(metaEl,[w.role||'子智能体',w.model,w.tabIsolation?'后台调研':'',activity].filter(Boolean).join(' · '));
    setText(stateEl,state);
    setText(durationEl,dur);
    durationEl.hidden=!dur;
    setText(fullPrompt,prompt);
    patchWorkerActivity(activityList,recent);
    const sites=Array.isArray(w.sourceSites)?w.sourceSites.join(' · '):'';
    setText(result,[w.error||w.outputPreview,sites].filter(Boolean).join('\n'));
    result.hidden=!w.error&&!w.outputPreview&&!sites;
    result.className=w.error?'worker-result is-error':'worker-result';
    return li;
  });
  reconcileChildren(list,liNodes);
}
