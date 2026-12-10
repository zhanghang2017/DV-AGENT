import assert from 'node:assert/strict';
import test from 'node:test';

import {renderTodoPanelHTML, renderWorkerPanelHTML} from '../src/ui/task-panels.js';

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
});
