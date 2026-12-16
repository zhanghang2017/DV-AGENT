import assert from 'node:assert/strict';
import test from 'node:test';

import {patchTodoPanel,patchWorkerPanel} from '../src/ui/task-panels.js';
import {createTurnView} from '../src/ui/turn-view.js';

function createPanelMockDoc(){
  const makeEl=(tag)=>{
    const el={
      tagName:tag.toUpperCase(),
      className:'',
      hidden:false,
      dataset:{},
      children:[],
      attributes:{},
      scrollTop:0,
      _text:'',
      _innerHTML:'',
      get firstElementChild(){return this.children[0]??null;},
      get firstChild(){return this.firstElementChild;},
      get nextSibling(){return this.nextElementSibling;},
      get nextElementSibling(){
        if(!this.parentNode)return null;
        const idx=this.parentNode.children.indexOf(this);
        return this.parentNode.children[idx+1]??null;
      },
      get textContent(){return this._text;},
      set textContent(v){this._text=String(v??'');},
      get innerHTML(){return this._innerHTML;},
      set innerHTML(v){
        this._innerHTML=String(v??'');
        if(this._innerHTML.includes('worker-card-row')){
          const card=makeEl('details'),row=makeEl('summary'),body=makeEl('span');
          const state=makeEl('span'),detail=makeEl('div');
          body.append(makeEl('span'),makeEl('span'));
          state.append(makeEl('span'),makeEl('span'),makeEl('span'));
          state.firstElementChild.append(makeEl('svg'));
          detail.append(makeEl('div'),makeEl('ol'),makeEl('div'));
          row.append(makeEl('span'),body,state,makeEl('span'));
          card.append(row,detail);
          this.append(card);
        }else if(this._innerHTML.includes('todo-header-main')){
          const main=makeEl('span'),right=makeEl('span');
          main.append(makeEl('svg'),makeEl('span'),makeEl('span'),makeEl('span'));
          right.append(makeEl('span'),makeEl('span'));
          this.append(main,right);
        }else if(this._innerHTML.includes('<textarea')){
          this.append(makeEl('textarea'));
        }else if(this._innerHTML.includes('<button')){
          this.append(makeEl('button'),makeEl('button'));
        }else if(this._innerHTML.includes('<svg')){
          const svg=makeEl('svg');
          this.children=[svg];
        }else{
          this.children=[];
        }
      },
      setAttribute(name,value){this.attributes[name]=value;},
      addEventListener(){},
      contains(node){return node===this||this.children.some(child=>child.contains(node));},
      append(...nodes){for(const n of nodes)this.insertBefore(n,null);},
      insertBefore(node,ref){
        if(node.parentNode){const i=node.parentNode.children.indexOf(node);if(i>=0)node.parentNode.children.splice(i,1);}
        node.parentNode=this;
        const idx=ref?this.children.indexOf(ref):-1;
        if(idx>=0)this.children.splice(idx,0,node);else this.children.push(node);
      },
      remove(){if(this.parentNode){const i=this.parentNode.children.indexOf(this);if(i>=0)this.parentNode.children.splice(i,1);this.parentNode=null;}},
      replaceChildren(...nodes){this.children=[];this.append(...nodes);},
      querySelector(sel){
        const cls=sel.replace(':scope > .','');
        return this.children.find(c=>c.className.split(' ').includes(cls))??null;
      },
      classList:{contains:c=>el.className.split(' ').includes(c)}
    };
    el.ownerDocument=doc;
    return el;
  };
  const doc={createElement:makeEl};
  return doc;
}

test('cancelled workers render a terminal state without a running spinner',()=>{
  const doc=createPanelMockDoc(),panel=doc.createElement('div');
  patchWorkerPanel(panel,[{id:'queued',prompt:'未启动任务',status:'cancelled',activity:'已取消',durationMs:0,error:'任务已取消'}]);
  const li=panel.querySelector(':scope > .worker-list').firstElementChild;
  const state=li.firstElementChild.firstElementChild.children[2];
  assert.equal(li.dataset.status,'cancelled');
  assert.equal(state.children[0].hidden,true);
  assert.equal(state.children[1].textContent,'已取消');
});

test('patchWorkerPanel and patchTodoPanel reuse spinning SVG nodes across progress updates', () => {
  const doc = createPanelMockDoc();
  const workerPanel = doc.createElement('div');
  const run1 = {
    runId: 'r4',
    workers: [{id: 'w1', prompt: '抓取数据', status: 'running', activity: '请求中', durationMs: 500}]
  };
  patchWorkerPanel(workerPanel, run1.workers);
  const list = workerPanel.querySelector(':scope > .worker-list');
  const card = list.firstElementChild.firstElementChild;
  card.open = true;
  const row = card.firstElementChild;
  const firstSvg = row.children[2].children[0].firstElementChild;
  assert.ok(firstSvg);

  const run2 = {
    runId: 'r4',
    workers: [{id: 'w1', prompt: '抓取数据', model: 'example-model', status: 'running', activity: '解析中', durationMs: 1200}]
  };
  patchWorkerPanel(workerPanel, run2.workers);
  const secondSvg = row.children[2].children[0].firstElementChild;
  assert.equal(secondSvg, firstSvg);
  assert.equal(list.firstElementChild.firstElementChild, card);
  assert.equal(card.open,true);
  assert.equal(row.children[1].children[1].textContent, '子智能体 · example-model · 解析中');
  assert.equal(row.children[2].children[1].textContent, '执行中');
  assert.equal(row.children[2].children[2].textContent, '1.2s');
  const activity=Array.from({length:6},(_,i)=>({id:`step-${i}`,kind:'tool',label:'web_fetch',status:i===5?'running':'succeeded'}));
  patchWorkerPanel(workerPanel,[{...run2.workers[0],recentActivity:activity}]);
  const activityList=card.children[1].children[1];
  const current=activityList.children.at(-1);
  assert.equal(activityList.hidden,false);
  assert.equal(activityList.children.length,5);
  assert.equal(row.children[1].children[1].textContent,'子智能体 · example-model · 正在读取网页');
  activity[5]={...activity[5],status:'timeout',durationMs:2500};
  patchWorkerPanel(workerPanel,[{...run2.workers[0],recentActivity:activity}]);
  assert.equal(activityList.children.at(-1),current);
  assert.equal(current.children[1].textContent,'超时 · 2.5s');
  assert.equal(card.open,true);

  const todoPanel = doc.createElement('div');
  patchTodoPanel(todoPanel, {
    run: {runId: 'r4', graphNode: 'executor_node', todos: [{id: 't1', title: '步骤 1', status: 'in_progress'}]},
    collapsed: false
  });
  const todoList = todoPanel.querySelector(':scope > .todo-list');
  const todoSvg1 = todoList.children[0].children[0].firstElementChild;
  patchTodoPanel(todoPanel, {
    run: {runId: 'r4', graphNode: 'verify_node', todos: [{id: 't1', title: '步骤 1（进行中）', status: 'in_progress'}]},
    collapsed: false
  });
  const todoSvg2 = todoList.children[0].children[0].firstElementChild;
  assert.equal(todoSvg2, todoSvg1);
  assert.equal(todoList.children[0].children[1].title,'步骤 1（进行中）');
  patchTodoPanel(todoPanel,{run:null});
  assert.equal(todoPanel.hidden,true);
});

test('a turn shows inline subtask cards only while a batch is in progress', () => {
  const doc = createPanelMockDoc();
  globalThis.document = doc;
  const root = doc.createElement('div');
  const view = createTurnView(root);
  const messages = [{role:'user',runId:'r1',_position:0},{role:'user',runId:'r2',_position:1}];
  const entries = new Map(messages.map(message=>[message._position,{node:doc.createElement('div')}]));
  const run = {runId:'r1',status:'running',graphNode:'executor_node',workers:[
    {id:'w1',prompt:'排队任务',status:'queued'},
    {id:'w2',prompt:'正在检查',status:'running'},
    {id:'w3',prompt:'检查页面 <A>',status:'succeeded',outputPreview:'已找到结果'},
    {id:'w4',prompt:'核对来源',status:'failed',error:'超时'}
  ]};
  view.render(messages,entries,[],run);
  const turn = root.children[1];
  const [details,workers] = turn.children;
  assert.equal(root.children[2],entries.get(1).node);
  assert.equal(workers.className,'worker-panel');
  assert.equal(details.className,'work-step');
  assert.equal(workers.attributes['aria-label'],'子任务');
  const workerList = workers.firstElementChild;
  assert.equal(workerList.className,'worker-list');
  assert.equal(workerList.children.length,4);
  const live = {...run,todos:[{id:'t1',title:'浏览页面',status:'in_progress'}]};
  view.render(messages,entries,[],live);
  assert.equal(turn.children[1],workers);
  assert.equal(turn.querySelector(':scope > .todo-panel'),null);
  assert.equal(workerList.children[2].firstElementChild.firstElementChild.children[1].children[0].textContent,'检查页面 <A>');
  assert.equal(workerList.children[3].firstElementChild.children[1].children[2].textContent,'超时');
  const settled = live.workers.map(worker=>({...worker,status:worker.status==='failed'?'failed':'succeeded'}));
  view.render(messages,entries,[],{...live,workers:settled});
  assert.equal(turn.querySelector(':scope > .worker-panel'),null);
  view.render(messages,entries,[],{...live,workers:[{id:'new',prompt:'下一批',status:'queued'}]});
  const nextBatch = turn.querySelector(':scope > .worker-panel');
  assert.equal(nextBatch.firstElementChild.children.length,1);
  assert.equal(nextBatch.firstElementChild.firstElementChild.dataset.workerKey,'new');
  const answer = {role:'assistant',runId:'r1',_position:2,content:'已检查来源'};
  const node = doc.createElement('div'),body = doc.createElement('div');
  node.append(body);
  const process={restoreBody:()=>node.append(body)};
  entries.set(answer._position,{message:answer,node,body,process});
  const completed = {...live,status:'succeeded',answerMessageIndex:2};
  view.render([...messages,answer],entries,[completed],null);
  assert.equal(root.contains(nextBatch),false);
  assert.equal(root.contains(body),true);
  assert.equal(body.parentNode.className,'turn-answer message assistant');
  const history = doc.createElement('div');
  createTurnView(history).render([...messages,answer],entries,[completed],null);
  const historicalTurn=history.children.find(child=>child.className==='assistant-turn');
  assert.equal(historicalTurn.querySelector(':scope > .worker-panel'),null);
});

test('plan confirmation keeps its feedback and actions across live updates', () => {
  const doc = createPanelMockDoc();
  const panel = doc.createElement('section');
  const run = {runId:'r2',plan:{status:'pending',summary:'先检查再执行'},todos:[{id:'1',title:'检查页面'}]};
  assert.equal(patchTodoPanel(panel,{run,collapsed:true}).collapsed,false);
  const getFeedback = ()=>panel.querySelector(':scope > .plan-feedback-wrap').firstElementChild;
  const feedback = getFeedback();
  feedback.value='补上窄面板验证';
  patchTodoPanel(panel,{run:{...run,plan:{...run.plan,summary:'已更新计划'}}});
  assert.equal(getFeedback(),feedback);
  assert.equal(feedback.value,'补上窄面板验证');
  const [reject,approve] = panel.querySelector(':scope > .plan-actions').children;
  assert.equal(reject.textContent,'按意见修改');
  assert.equal(reject.dataset.planReject,run.runId);
  assert.equal(approve.dataset.planApprove,run.runId);
  patchTodoPanel(panel,{run:{...run,plan:{status:'approved'}}});
  assert.equal(panel.querySelector(':scope > .plan-actions'),null);
  assert.equal(panel.querySelector(':scope > .plan-feedback-wrap'),null);
});
