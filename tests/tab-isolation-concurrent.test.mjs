import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { DesktopHost } from '../dist/desktop/host.js';
import { Repository } from '../dist/desktop/repository.js';
import { TabStore } from '../dist/desktop/tab-store.js';

function createMockTabs() {
  const map = new Map([
    ['tab-1', { id: 'tab-1', revision: 1, url: 'https://a.test', view: { webContents: { getURL: () => 'https://a.test', isDestroyed: () => false } } }],
    ['tab-2', { id: 'tab-2', revision: 1, url: 'https://b.test', view: { webContents: { getURL: () => 'https://b.test', isDestroyed: () => false } } }],
  ]);
  return { items:[...map.values()], get: (id) => { const t = map.get(id); if (!t) throw new Error('missing'); return t; } };
}

function autoApproveBrowserOps(ref) {
  return () => {
    const h = ref.current;
    if (!h) return;
    for (const p of h.pendingPermissions()) {
      if (p.scope.startsWith('browser-op:')) h.answer(p.id, 'once');
    }
  };
}

test('switching cannot steal another run tab and retains earlier leases until finish',async()=>{
  const tabs={...createMockTabs(),select:()=>{}};
  const ref={current:null};
  const host=new DesktopHost(tabs,autoApproveBrowserOps(ref),()=>{},()=>false);
  ref.current=host;
  host.register({runId:'a',chatId:'ca',tabId:'tab-1',sharedTabGrants:[{id:'tab-2',grantedOrigin:'https://b.test'}]});
  host.register({runId:'b',chatId:'cb',tabId:'tab-2'});
  await assert.rejects(host.execute('browser.run',{runId:'a',name:'browser_tabs',args:{action:'select',index:1}}),/其他任务占用/);
  assert.equal(host.activeRuns.find(r=>r.runId==='a').target.tabId,'tab-1');
  host.finish('b');
  await host.execute('browser.run',{runId:'a',name:'browser_tabs',args:{action:'select',index:1}});
  assert.throws(()=>host.register({runId:'c',chatId:'cc',tabId:'tab-1'}),/其他任务占用/);
  host.finish('a');
  assert.equal(host.register({runId:'c',chatId:'cc',tabId:'tab-1'}),true);
  host.finish('c');
});

test('concurrent claims for an unowned tab allow exactly one owner',async()=>{
  const tabs=createMockTabs(),get=tabs.get;
  tabs.get=id=>id==='tab-3'?{id,url:'https://c.test',view:{webContents:{getURL:()=>'https://c.test',isDestroyed:()=>false}}}:get(id);tabs.select=()=>{};
  tabs.items.push({id:'tab-3',url:'https://c.test',view:{webContents:{getURL:()=>'https://c.test'}}});
  const ref={current:null};
  const host=new DesktopHost(tabs,autoApproveBrowserOps(ref),()=>{},()=>false);
  ref.current=host;
  host.register({runId:'a',chatId:'ca',tabId:'tab-1',sharedTabGrants:[{id:'tab-3',grantedOrigin:'https://c.test'}]});
  host.register({runId:'b',chatId:'cb',tabId:'tab-2',sharedTabGrants:[{id:'tab-3',grantedOrigin:'https://c.test'}]});
  const outcomes=await Promise.allSettled(['a','b'].map(runId=>host.execute('browser.run',{runId,name:'browser_tabs',args:{action:'select',index:1}})));
  assert.equal(outcomes.filter(r=>r.status==='fulfilled').length,1);
  assert.equal(outcomes.filter(r=>r.status==='rejected').length,1);
  host.reset();
});

test('DesktopHost supports concurrent runs across different tabs with isolated permissions and per-tab locks', async () => {
  const tabs = createMockTabs();
  const host = new DesktopHost(tabs, () => {}, () => {}, () => false);
  host.builtinMcp.register({
    id: 'playwright', name: 'Playwright MCP', version: '0.0.88', status: 'ready',
    connect: async () => {}, listTools: async () => [],
    call: async () => ({ content: [{ type: 'text', text: 'ok' }] }),
    release: async () => {}, dispose: async () => {},
  });

  assert.equal(host.register({ runId: 'run-1', chatId: 'chat-1', tabId: 'tab-1' }), true);
  assert.equal(host.register({ runId: 'run-2', chatId: 'chat-2', tabId: 'tab-2' }), true);
  assert.equal(host.activeRuns.length, 2);

  // Same tab or same chat rejects concurrent registration
  assert.throws(() => host.register({ runId: 'run-3', chatId: 'chat-3', tabId: 'tab-1' }), /当前标签页已有任务/);
  assert.throws(() => host.register({ runId: 'run-3', chatId: 'chat-2', tabId: 'tab-3' }), /当前对话已有任务/);

  // Concurrent authorizations across tab-1 and tab-2 remain independent
  const p1 = host.execute('browser.run', { runId: 'run-1', name: 'browser_navigate', args: { url: 'https://a.test/2' } }).catch(e => e.message);
  const p2 = host.execute('browser.run', { runId: 'run-2', name: 'browser_navigate', args: { url: 'https://b.test/2' } }).catch(e => e.message);
  for (let i = 0; i < 20 && host.pendingPermissions().length < 2; i++) await new Promise(r => setTimeout(r, 10));

  assert.equal(host.pendingPermissions().length, 2);
  const permTab2 = host.permissionFor('tab-2');
  assert.equal(permTab2.runId, 'run-2');
  assert.equal(permTab2.scope, 'browser-op:navigate');
  host.answer(permTab2.id, 'deny');
  assert.equal(await p2, '用户拒绝本轮浏览器操作授权');

  const permTab1 = host.permissionFor('tab-1');
  assert.equal(permTab1.runId, 'run-1');
  assert.equal(permTab1.scope, 'browser-op:navigate');
  host.answer(permTab1.id, 'deny');
  assert.equal(await p1, '用户拒绝本轮浏览器操作授权');

  host.finish('run-1');
  host.finish('run-2');
  assert.equal(host.activeRuns.length, 0);
});

test('SQLite v5 persists tab chatId/sideOpen and filters chats by sourceOrigin and message content', async (t) => {
  const dir = await mkdtemp(path.join(tmpdir(), 'dv-tab-iso-'));
  const credentials = { encrypt: async (v) => Buffer.from(v, 'utf8'), decrypt: async (b) => b.toString('utf8') };
  const repo = new Repository(dir, credentials);
  t.after(async () => {
    await repo.close().catch(() => {});
    await rm(dir, { recursive: true, force: true, maxRetries: 10 });
  });

  await repo.load();
  const store = new TabStore(repo);
  store.tabs = {
    urls: ['https://github.com/a', 'https://figma.com/b'],
    items: [
      { url: 'https://github.com/a', chatId: 'chat-a', sideOpen: true },
      { url: 'https://figma.com/b', chatId: 'chat-b', sideOpen: false },
    ],
    active: 1,
  };
  await store.save();

  const reloaded = new TabStore(repo);
  await reloaded.load();
  assert.equal(reloaded.tabs.active, 1);
  assert.deepEqual(reloaded.tabs.items, [
    { url: 'https://github.com/a', chatId: 'chat-a', sideOpen: true },
    { url: 'https://figma.com/b', chatId: 'chat-b', sideOpen: false },
  ]);

  await repo.call('newChat', {
    id: 'chat-a',
    title: 'GitHub PR Review',
    modelId: 'm1',
    sourceUrl: 'https://github.com/a',
    sourceTitle: 'Repo A',
    sourceOrigin: 'https://github.com',
    messages: [{ role: 'user', content: 'Check memory leak in worker' }],
    traces: [],
    updated: 100,
  });
  await repo.call('newChat', {
    id: 'chat-b',
    title: 'Figma Export',
    modelId: 'm1',
    sourceUrl: 'https://figma.com/b',
    sourceTitle: 'Design B',
    sourceOrigin: 'https://figma.com',
    messages: [{ role: 'user', content: 'Export header icon' }],
    traces: [],
    updated: 200,
  });

  const byOrigin = await repo.listChats({ origin: 'https://github.com' });
  assert.equal(byOrigin.items.length, 1);
  assert.equal(byOrigin.items[0].id, 'chat-a');

  const byContent = await repo.listChats({ query: 'memory leak' });
  assert.equal(byContent.items.length, 1);
  assert.equal(byContent.items[0].id, 'chat-a');
});
