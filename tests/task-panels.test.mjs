import assert from 'node:assert/strict';
import test from 'node:test';

import {renderTodoPanelHTML, renderWorkerPanelHTML, patchTodoPanel, patchWorkerPanel} from '../src/ui/task-panels.js';

function createPanelMockDoc(){
  const makeEl=(tag)=>{
    const el={
      tagName:tag.toUpperCase(),
      className:'',
      hidden:false,
      dataset:{},
      children:[],
      scrollTop:0,
      _text:'',
      _innerHTML:'',
      get firstElementChild(){return this.children[0]??null;},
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
        if(this._innerHTML.includes('worker-toggle-main')){
          const m=makeEl('span'),r=makeEl('span');
          m.children=[makeEl('span'),makeEl('span'),makeEl('span'),makeEl('span')];
          r.children=[makeEl('span'),makeEl('span')];
          this.children=[m,r];
        }else if(this._innerHTML.includes('worker-item-row')){
          const row=makeEl('div'),det=makeEl('div');
          row.children=[makeEl('span'),makeEl('span'),makeEl('span'),makeEl('span')];
          this.children=[row,det];
        }else if(this._innerHTML.includes('todo-header-main')){
          const m=makeEl('span'),r=makeEl('span');
          m.children=[makeEl('span'),makeEl('span'),makeEl('span'),makeEl('span')];
          r.children=[makeEl('span'),makeEl('span')];
          this.children=[m,r];
        }else if(this._innerHTML.includes('<svg')){
          const svg=makeEl('svg');
          this.children=[svg];
        }else{
          this.children=[];
        }
      },
      setAttribute(){},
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

test('renderTodoPanelHTML hides when no todos, plan, or node', () => {
  const res = renderTodoPanelHTML({run: {runId: 'r1'}, active: null, collapsed: false});
  assert.equal(res.visible, false);
  assert.equal(res.html, '');
});

test('renderTodoPanelHTML renders lightweight animated status line when only graphNode is active', () => {
  const run = {runId: 'r-node', graphNode: 'planner_node'};
  const res = renderTodoPanelHTML({run, active: run, collapsed: false});
  assert.equal(res.visible, true);
  assert.equal(res.statusOnly, true);
  assert.match(res.html, /todo-status-line/);
  assert.match(res.html, /is-spinning/);
  assert.match(res.html, /规划中…/);
  assert.doesNotMatch(res.html, /当前状态/);
  assert.doesNotMatch(res.html, /todo-node-badge/);
});

test('renderTodoPanelHTML renders Codex-style icons and supports collapse', () => {
  const run = {
    runId: 'r1',
    graphNode: 'executor_node',
    todos: [
      {id: '1', title: '读取页面', status: 'done'},
      {id: '2', title: '分析结构', status: 'in_progress'},
      {id: '3', title: '生成结论', status: 'pending'}
    ]
  };
  const expanded = renderTodoPanelHTML({run, active: run, collapsed: false});
  assert.equal(expanded.visible, true);
  assert.equal(expanded.collapsed, false);
  assert.match(expanded.html, /todo-status-icon/);
  assert.match(expanded.html, /is-spinning/);
  assert.match(expanded.html, /1\/3/);
  assert.match(expanded.html, /分步执行/);
  assert.doesNotMatch(expanded.html, /todo-badge/);

  const collapsed = renderTodoPanelHTML({run, active: run, collapsed: true});
  assert.equal(collapsed.visible, true);
  assert.equal(collapsed.collapsed, true);
  assert.match(collapsed.html, /分析结构/);
  assert.doesNotMatch(collapsed.html, /<ul class="todo-list">/);
});

test('renderTodoPanelHTML keeps pending plan expanded with actions', () => {
  const run = {
    runId: 'r2',
    graphNode: 'await_confirm',
    plan: {status: 'pending', summary: '先检查再执行'},
    todos: [{id: '1', title: '检查页面', status: 'pending'}]
  };
  const res = renderTodoPanelHTML({run, active: run, collapsed: true});
  assert.equal(res.collapsed, false);
  assert.match(res.html, /data-plan-approve="r2"/);
  assert.match(res.html, /data-plan-reject="r2"/);
});

test('renderWorkerPanelHTML is collapsed by default and expands to show worker status', () => {
  const run = {
    runId: 'r3',
    workers: [
      {id: 'w1', prompt: '读取文档 <A>', status: 'running', activity: '调用工具: browser_read', durationMs: 1250},
      {id: 'w2', prompt: '检索接口', status: 'succeeded', activity: '已完成', durationMs: 840, outputPreview: 'ok'},
      {id: 'w3', prompt: '核对权限', status: 'failed', activity: '失败', durationMs: 400, error: '超时'}
    ]
  };
  const collapsed = renderWorkerPanelHTML({run, expanded: false});
  assert.equal(collapsed.visible, true);
  assert.equal(collapsed.expanded, false);
  assert.match(collapsed.html, /子任务运行中/);
  assert.match(collapsed.html, /1 运行 · 1\/3/);
  assert.match(collapsed.html, /aria-expanded="false"/);
  assert.doesNotMatch(collapsed.html, /<ul class="worker-list">/);

  const expanded = renderWorkerPanelHTML({run, expanded: true});
  assert.equal(expanded.visible, true);
  assert.equal(expanded.expanded, true);
  assert.match(expanded.html, /aria-expanded="true"/);
  assert.match(expanded.html, /读取文档 &lt;A&gt;/);
  assert.match(expanded.html, /调用工具: browser_read · 1\.3s/);
  assert.match(expanded.html, /超时/);
  assert.match(expanded.html, /status-icon-slot/);
});

test('patchWorkerPanel and patchTodoPanel reuse spinning SVG nodes across progress updates', () => {
  const doc = createPanelMockDoc();
  const workerPanel = doc.createElement('div');
  const run1 = {
    runId: 'r4',
    workers: [{id: 'w1', prompt: '抓取数据', status: 'running', activity: '请求中', durationMs: 500}]
  };
  patchWorkerPanel(workerPanel, {run: run1, expanded: true});
  const list = workerPanel.querySelector(':scope > .worker-list');
  list.scrollTop = 42;
  const firstSvg = list.children[0].children[0].children[0].firstElementChild;
  assert.ok(firstSvg);

  const run2 = {
    runId: 'r4',
    workers: [{id: 'w1', prompt: '抓取数据', status: 'running', activity: '解析中', durationMs: 1200}]
  };
  patchWorkerPanel(workerPanel, {run: run2, expanded: true});
  const secondSvg = list.children[0].children[0].children[0].firstElementChild;
  assert.equal(secondSvg, firstSvg);
  assert.equal(list.scrollTop, 42);
  assert.equal(list.children[0].children[0].children[3].textContent, '解析中 · 1.2s');

  const todoPanel = doc.createElement('div');
  patchTodoPanel(todoPanel, {
    run: {runId: 'r4', graphNode: 'executor_node', todos: [{id: 't1', title: '步骤 1', status: 'in_progress'}]},
    active: {runId: 'r4'},
    collapsed: false
  });
  const todoList = todoPanel.querySelector(':scope > .todo-list');
  const todoSvg1 = todoList.children[0].children[0].firstElementChild;
  patchTodoPanel(todoPanel, {
    run: {runId: 'r4', graphNode: 'verify_node', todos: [{id: 't1', title: '步骤 1（进行中）', status: 'in_progress'}]},
    active: {runId: 'r4'},
    collapsed: false
  });
  const todoSvg2 = todoList.children[0].children[0].firstElementChild;
  assert.equal(todoSvg2, todoSvg1);
});
