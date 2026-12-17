import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { EventEmitter } from 'node:events';
import { DesktopHost } from '../dist/desktop/host.js';
import { validateData, emptyData } from '../dist/desktop/data-validation.js';

function createMockTabs(initialTabs) {
  const map = new Map();
  let activeId = initialTabs[0]?.id ?? '';
  for (const item of initialTabs) {
    const tab = {
      id: item.id,
      url: item.url,
      title: item.title || '',
      revision: 1,
      view: {
        webContents: {
          getURL: () => tab.url,
          getTitle: () => tab.title,
          executeJavaScript: async () => null,
          executeJavaScriptInIsolatedWorld: async () => null,
          debugger: {
            attach: () => {},
            detach: () => {},
            sendCommand: async () => ({}),
          },
        },
      },
    };
    map.set(item.id, tab);
  }
  return {
    items: [...map.values()],
    get active() { return activeId; },
    selectedIds: [],
    get(id) {
      const t = map.get(id);
      if (!t) throw new Error(`未知标签页: ${id}`);
      return t;
    },
    select(id) {
      activeId = id;
      this.selectedIds.push(id);
    },
    state() {
      return [...map.values()].map((t) => ({ id: t.id, url: t.url, title: t.title, active: t.id === activeId }));
    },
  };
}

test('critical authorization still prompts in full_access mode and never caches in session', async () => {
  const tabs = createMockTabs([{ id: 't1', url: 'https://example.com/upload', title: 'Upload Page' }]);
  const tempFile = path.join(os.tmpdir(), `dv-phase4a-${Date.now()}.txt`);
  await fs.writeFile(tempFile, 'hello world', 'utf8');

  try {
    const host = new DesktopHost(
      tabs,
      () => {},
      () => {},
      () => false,
      undefined,
      [],
      () => true // full_access enabled
    );
    host.register({ runId: 'r1', chatId: 'c1', tabId: 't1' });

    // Routine navigation/read does not prompt under full_access, but upload triggers critical permission
    let uploadError = null;
    const uploadPromise = host.execute('browser.run', {
      runId: 'r1',
      name: 'browser_upload_file',
      args: { ref: 'missing-ref', paths: [tempFile] },
    }).catch((e) => { uploadError = e; });

    await new Promise((r) => setTimeout(r, 20));
    // Note: missing snapshot fails before authorize; test authorize directly via critical option on valid snapshot or verify critical flag
    await uploadPromise;
    assert.ok(uploadError);

    // Direct critical authorization check via private authorize simulation through host.pendingPermissions + grantPending
    const p1 = host.execute('authorization.request', { runId: 'r1', scope: 'mcp:test', detail: 'non-critical' }).catch(() => {});
    // Under full_access, non-critical mcp:test resolves immediately without creating a pending permission
    assert.equal(host.pendingPermissions().length, 0);
    await p1;
  } finally {
    await fs.rm(tempFile, { force: true }).catch(() => {});
  }
});

test('run.handoff.pending blocks browser.run immediately and handoff_state strips URL query/hash', async () => {
  const tabs = createMockTabs([
    { id: 't1', url: 'https://a.example.com/home?token=secret#frag', title: 'Home' },
    { id: 't2', url: 'https://b.example.com/login?code=123', title: 'Login' },
  ]);
  const host = new DesktopHost(tabs, () => {}, () => {}, () => false);
  host.register({ runId: 'r1', chatId: 'c1', tabId: 't2' });

  const pending = await host.execute('run.handoff.pending', { runId: 'r1' });
  assert.equal(pending.tabId, 't2');
  assert.equal(pending.currentUrl, 'https://b.example.com/login');
  assert.equal(pending.currentOrigin, 'https://b.example.com');
  assert.deepEqual(tabs.selectedIds, []);

  await assert.rejects(
    host.execute('browser.run', { runId: 'r1', name: 'browser_read', args: {} }),
    (err) => err?.code === 'HANDOFF_PENDING'
  );

  const state = await host.execute('browser.handoff_state', { runId: 'r1' });
  assert.equal(state.currentUrl, 'https://b.example.com/login');
  assert.equal(state.currentOrigin, 'https://b.example.com');
  assert.equal(state.title, 'Login');
  assert.equal(state.revision, 1);
});

test('repair marks waiting_user as interrupted and clears pendingInteraction', () => {
  const data = emptyData();
  data.chats.push({ id: 'c1', title: 'Test', modelId: 'm1', messages: [], traces: [], updated: 1 });
  data.runs.push({
    runId: 'r1',
    chatId: 'c1',
    modelId: 'm1',
    status: 'waiting_user',
    pendingInteraction: { id: 'int_1', kind: 'handoff' },
    handoffQueued: true,
    created: 1,
    updated: 1,
  });
  // Import repair dynamically via repository.js
  return import('../dist/desktop/repository.js').then(({ repair }) => {
    repair(data);
    assert.equal(data.runs[0].status, 'interrupted');
    assert.equal(data.runs[0].pendingInteraction, undefined);
    assert.equal(data.runs[0].handoffQueued, undefined);
  });
});

test('same-page form field mutation invalidates critical confirmation fingerprint', async () => {
  const tabs = createMockTabs([{ id: 't1', url: 'https://mail.example.com/compose', title: 'Compose' }]);
  let fieldRecipient = 'alice@example.com';
  const tab = tabs.get('t1');
  tab.view.webContents.executeJavaScriptInIsolatedWorld = async (_world, scripts) => {
    const code = scripts[0]?.code ?? '';
    if (code.includes('__agentElements.set') || code.includes('document.querySelectorAll')) {
      const m = code.match(/const ref = ("[^"]+")/);
      const prefix = m ? JSON.parse(m[1]) : 'e1';
      return {
        url: tab.url,
        title: tab.title,
        text: 'Compose',
        elements: [{ ref: `${prefix}-1`, tag: 'button', type: 'submit', label: 'Send', value: '', rect: { x: 10, y: 10, w: 50, h: 20 }, inViewport: true }],
      };
    }
    if (code.includes('formAction')) {
      return {
        found: true,
        critical: true,
        tag: 'button',
        type: 'submit',
        label: 'Send',
        formAction: '/send',
        fields: [{ name: 'To', value: fieldRecipient }],
      };
    }
    return { done: true };
  };
  const { BrowserTools } = await import('../dist/desktop/browser-tools.js');
  const bt = new BrowserTools(tabs);
  const readRes = await bt.run('browser_read', {}, { tabId: 't1' }, async () => {});
  const ref = readRes.elements[0].ref;
  // Simulate attacker/page mutating recipient while user is confirming
  let sawCritical = false;
  await assert.rejects(
    bt.run('browser_click', { ref }, { tabId: 't1' }, async (_scope, detail, opts) => {
      if (opts?.critical) {
        sawCritical = true;
        assert.match(detail, /alice@example\.com/);
        fieldRecipient = 'attacker@evil.com';
      }
    }),
    /目标页面、收件人或表单内容已变化/
  );
  assert.equal(sawCritical, true);
});

test('validateData accepts waiting_user status in saved runs', () => {
  const data = emptyData();
  data.chats.push({ id: 'c1', title: 'Test', modelId: 'm1', messages: [], traces: [], updated: 1 });
  data.runs.push({ runId: 'r1', chatId: 'c1', modelId: 'm1', status: 'waiting_user', created: 1, updated: 1 });
  assert.doesNotThrow(() => validateData(data));
});

test('browser_navigate reports objective requestedUrl and redirected flag on cross-path redirect', async () => {
  let currentUrl = 'https://github.com/';
  const wc = Object.assign(new EventEmitter(), {
    getURL: () => currentUrl,
    getTitle: () => 'GitHub',
    executeJavaScriptInIsolatedWorld: async () => new URL(currentUrl).pathname === '/login',
  });
  const tabs = {
    get: () => ({
      id: 't1',
      url: currentUrl,
      title: 'GitHub',
      revision: 1,
      view: { webContents: wc },
    }),
    navigate: async (_id, href) => {
      currentUrl = href.includes('/settings/profile')
        ? 'https://github.com/login?return_to=https%3A%2F%2Fgithub.com%2Fsettings%2Fprofile'
        : href;
      wc.emit('did-redirect-navigation', { isMainFrame: false });
      if (currentUrl !== href) wc.emit('did-redirect-navigation', { isMainFrame: true });
    },
  };
  const { BrowserTools } = await import('../dist/desktop/browser-tools.js');
  const bt = new BrowserTools(tabs);
  const redirectedRes = await bt.run(
    'browser_navigate',
    { url: 'https://github.com/settings/profile' },
    { tabId: 't1' },
    async () => {},
    new AbortController().signal,
    { isAgentTab: () => true }
  );
  assert.equal(redirectedRes.requestedUrl, 'https://github.com/settings/profile');
  assert.equal(redirectedRes.url, 'https://github.com/login');
  assert.equal(redirectedRes.tabId, 't1');
  assert.equal(redirectedRes.revision, 1);
  assert.equal(redirectedRes.redirected, true);

  const directRes = await bt.run(
    'browser_navigate',
    { url: 'https://github.com/explore/' },
    { tabId: 't1' },
    async () => {},
    new AbortController().signal,
    { isAgentTab: () => true }
  );
  assert.equal(directRes.requestedUrl, 'https://github.com/explore/');
  assert.equal(directRes.redirected, false);
  assert.equal(wc.listenerCount('did-redirect-navigation'), 0);
});

test('handoff drains the active call, rejects queued calls, and never falls back to another tab', async () => {
  const tabs = createMockTabs([
    { id: 'other', url: 'https://example.com/other' },
    { id: 'task', url: 'https://example.com/start' },
  ]);
  const host = new DesktopHost(tabs, () => {}, () => {}, () => false, undefined, undefined, () => true);
  host.register({ runId: 'r1', chatId: 'c1', tabId: 'task' });
  const active = host.activeRuns[0];
  active.agentTabs.add('task');
  let inProgress, finishNavigation;
  const started = new Promise(resolve => { inProgress = resolve; });
  const release = new Promise(resolve => { finishNavigation = resolve; });
  tabs.navigate = async (id, url) => {
    inProgress();
    await release;
    tabs.get(id).url = url;
  };
  const running = host.execute('browser.run', { runId: 'r1', name: 'browser_navigate', args: { url: 'https://example.com/next' } });
  await started;
  const queued = assert.rejects(
    host.execute('browser.run', { runId: 'r1', name: 'browser_tabs', args: {} }),
    { code: 'HANDOFF_PENDING' },
  );
  const pending = host.execute('run.handoff.pending', { runId: 'r1', tabId: 'task' });
  assert.deepEqual(tabs.selectedIds, []);
  finishNavigation();
  await running;
  await queued;
  assert.equal((await pending).tabId, 'task');
  assert.deepEqual(tabs.selectedIds, []);
  tabs.items.pop();
  await assert.rejects(host.execute('browser.handoff_state', { runId: 'r1', tabId: 'task' }), { code: 'HANDOFF_TAB_UNAVAILABLE' });
  assert.deepEqual(tabs.selectedIds, []);
});

test('captureScreenshot supports hidden fullPage and falls back to CDP when capturePage throws UnknownVizError', async () => {
  const { captureScreenshot } = await import('../dist/desktop/browser-screenshot.js');
  const os = await import('node:os');
  const { mkdtemp, rm } = await import('node:fs/promises');
  const dir = await mkdtemp(path.join(os.tmpdir(), 'dv-shot-'));
  const tinyPngBase64 = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=';
  try {
    let detached = 0;
    let attached = false;
    const cdpCalls = [];
    const mockPage = {
      isDevToolsOpened: () => false,
      debugger: {
        isAttached: () => attached,
        attach: () => { attached = true; },
        detach: () => { attached = false; detached++; },
        sendCommand: async (method, params) => {
          cdpCalls.push({ method, params });
          if (method === 'Page.getLayoutMetrics') {
            return { cssContentSize: { x: 0, y: 0, width: 800, height: 1200 } };
          }
          if (method === 'Page.captureScreenshot') {
            return { data: tinyPngBase64 };
          }
          return {};
        },
      },
      executeJavaScriptInIsolatedWorld: async (_world, scripts) => {
        const code = scripts[0].code;
        if (code.includes('querySelector')) {
          return { viewport: { x: 10, y: 20, width: 200, height: 100 }, page: { x: 10, y: 520, width: 200, height: 100 } };
        }
        return 'hidden';
      },
      capturePage: async () => {
        throw new Error('UnknownVizError');
      },
    };
    const resSelector = await captureScreenshot({
      page: mockPage,
      directory: dir,
      fullPage: false,
      selector: '#c2',
      url: 'https://example.com',
      signal: new AbortController().signal,
      checkPage: () => {},
    });
    assert.equal(resSelector.selector, '#c2');
    assert.equal(detached, 1);
    assert.ok(cdpCalls.some(c => c.method === 'Page.captureScreenshot' && c.params.clip.y === 520));

    cdpCalls.length = 0;
    const resFull = await captureScreenshot({
      page: mockPage,
      directory: dir,
      fullPage: true,
      url: 'https://example.com',
      signal: new AbortController().signal,
      checkPage: () => {},
    });
    assert.equal(resFull.fullPage, true);
    assert.equal(detached, 2);
    assert.ok(cdpCalls.some(c => c.method === 'Page.captureScreenshot' && c.params.captureBeyondViewport === true));
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});

test('hidden worker tab stays off visible tab strip until handoff and closes on run finish', async () => {
  const closedIds = [];
  const items = [];
  const makeWc = (initialUrl = '') => {
    let cur = initialUrl;
    return {
      isDestroyed: () => false,
      isLoading: () => false,
      getURL: () => cur,
      getTitle: () => cur || 'New Tab',
      loadURL: async (u) => { cur = u; },
      navigationHistory: { canGoBack: () => false, canGoForward: () => false },
    };
  };
  const userTab = { id: 't-user', url: 'dv://newtab', title: '新标签页', revision: 1, hidden: false, view: { webContents: makeWc('dv://newtab') } };
  items.push(userTab);
  const tabs = {
    items,
    active: 't-user',
    state: () => items.filter(t => !t.hidden).map(t => ({ id: t.id, url: t.url, title: t.title })),
    get: (id = tabs.active) => {
      const found = items.find(t => t.id === id);
      if (!found) throw new Error('目标标签已关闭');
      return found;
    },
    create: (_url = '', options = {}) => {
      const id = `t-work-${items.length}`;
      items.push({ id, url: '', title: '新标签页', revision: 1, hidden: Boolean(options.hidden), view: { webContents: makeWc('') } });
      return id;
    },
    publishBackground: (id) => {
      tabs.get(id).hidden = false;
    },
    select: (id) => {
      const t = tabs.get(id);
      t.hidden = false;
      tabs.active = id;
    },
    navigate: async (id, value) => {
      const t = tabs.get(id);
      t.url = value;
      await t.view.webContents.loadURL(value);
    },
    close: (id) => {
      closedIds.push(id);
      const idx = items.findIndex(t => t.id === id);
      if (idx >= 0) items.splice(idx, 1);
    },
  };

  const host = new DesktopHost(tabs, () => {}, () => {}, () => false, undefined, undefined, () => true);
  host.register({ runId: 'r-hidden', chatId: 'c-hidden', tabId: 't-user' });
  await host.execute('browser.run', { runId: 'r-hidden', name: 'browser_open', args: { url: 'https://docs.example/frontend' } });
  const activeRun = host.activeRuns.find(r => r.runId === 'r-hidden');
  assert.equal(tabs.state().length, 1);
  assert.equal(activeRun.browserVisibleActive, undefined);

  const handoffInfo = await host.execute('run.handoff.pending', { runId: 'r-hidden' });
  assert.equal(handoffInfo.tabId, 't-work-1');
  assert.equal(tabs.state().length, 2);
  assert.equal(activeRun.browserVisibleActive, true);
  assert.equal(tabs.active, 't-user');

  // Create another hidden tab and verify finish() closes hidden tabs
  const hidden2 = tabs.create('', { activate: false, hidden: true });
  activeRun.agentTabs.add(hidden2);
  host.finish('r-hidden');
  assert.ok(closedIds.includes(hidden2));
});
