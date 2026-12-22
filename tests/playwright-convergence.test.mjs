import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { DesktopHost } from '../dist/desktop/host.js';
import { BuiltinMcpRegistry } from '../dist/desktop/builtin-mcp.js';
import { ProtectedElectronCdpBridge } from '../dist/desktop/electron-cdp-bridge.js';
import { buildUnifiedBrowserCatalog } from '../dist/desktop/browser-tools.js';
import { getBrowserToolCapabilities } from '../dist/desktop/tool-capabilities.js';

function createFakeTabs(initialTabs) {
  const items = initialTabs.map((t) => ({
    id: t.id,
    url: t.url,
    title: t.title || '',
    revision: t.revision ?? 1,
    hidden: !!t.hidden,
    agentWork: !!t.agentWork,
    lastMainResponse: { url: t.url, statusCode: 200, revision: t.revision ?? 1 },
    view: {
      webContents: {
        getURL: () => t.url,
        getTitle: () => t.title || '',
        isDestroyed: () => false,
      },
    },
  }));
  let seq = 1;
  return {
    items,
    active: items[0]?.id || '',
    state: () => items.map((t) => ({ id: t.id, url: t.url, title: t.title })),
    get(id) {
      const found = items.find((t) => t.id === id);
      if (!found) throw new Error('Tab not found: ' + id);
      return found;
    },
    create(url, opts = {}) {
      const id = `tab-created-${seq++}`;
      items.push({
        id,
        url: url || '',
        title: '',
        revision: 1,
        hidden: !!opts.hidden,
        agentWork: !!opts.agentWork,
        researchReady: Promise.resolve(),
        lastMainResponse: { url: url || '', statusCode: 200, revision: 1 },
        view: {
          webContents: {
            getURL: () => items.find((x) => x.id === id)?.url || '',
            getTitle: () => items.find((x) => x.id === id)?.title || '',
            isDestroyed: () => false,
          },
        },
      });
      return id;
    },
    close(id) {
      const idx = items.findIndex((t) => t.id === id);
      if (idx >= 0) items.splice(idx, 1);
    },
    async navigate(id, href) {
      const found = this.get(id);
      found.url = href;
      found.revision += 1;
      found.lastMainResponse = { url: href, statusCode: 200, revision: found.revision };
    },
  };
}

test('Phase 0: ProtectedElectronCdpBridge enforces active profile isolation and setActiveProfile', async () => {
  const bridge = new ProtectedElectronCdpBridge();
  try {
    const makeFakeWc = (targetId) => {
      let attached = false;
      return {
        isDestroyed: () => false,
        getURL: () => 'https://example.test/',
        getTitle: () => 'Test',
        getUserAgent: () => 'TestUA',
        once: () => {},
        off: () => {},
        debugger: {
          isAttached: () => attached,
          attach: () => { attached = true; },
          detach: () => { attached = false; },
          sendCommand: async () => ({ targetInfo: { targetId } }),
          on: () => {},
          off: () => {},
        },
      };
    };

    const wcA = makeFakeWc('target-a');
    const wcB = makeFakeWc('target-b');
    await bridge.attachTab('tab-a', wcA, 'profile-a');
    assert.equal(bridge.getActiveProfile(), 'profile-a');
    assert.equal(bridge.getBoundProfile('tab-a'), 'profile-a');

    // Cross-profile attach while profile-a is active must be rejected
    await assert.rejects(
      bridge.attachTab('tab-b', wcB, 'profile-b'),
      /跨身份标签页访问被拒绝/,
    );

    // Explicit profile switch detaches profile-a and allows profile-b
    bridge.setActiveProfile('profile-b');
    assert.equal(bridge.getBoundProfile('tab-a'), undefined);
    await bridge.attachTab('tab-b', wcB, 'profile-b');
    assert.equal(bridge.getActiveProfile(), 'profile-b');
    assert.equal(bridge.getBoundProfile('tab-b'), 'profile-b');
  } finally {
    await bridge.dispose();
  }
});

test('Phase 2: sensitive password/CAPTCHA inputs require handoff and outputs redact tokens + flag handoffRecommended', async () => {
  const fakeTabs = createFakeTabs([{ id: 'tab-1', url: 'https://login.example/auth', title: 'Login' }]);
  const host = new DesktopHost(fakeTabs, () => {}, () => {}, () => false, undefined, undefined, () => true);
  host.setBrowserProvider({
    id: 'playwright',
    name: 'Playwright MCP',
    version: '0.0.88',
    status: 'ready',
    connect: async () => {},
    listTools: async () => [],
    call: async () => ({
      source: 'official_playwright_mcp',
      tool: 'browser_snapshot',
      content: [{ type: 'text', text: 'textbox "Password" type="password" token=sk-secret1234567890abcdef' }],
    }),
    release: async () => {},
    dispose: async () => {},
  });
  host.register({ runId: 'r-sens', chatId: 'c-sens', tabId: 'tab-1' });

  // Password field automated typing must fail closed with HANDOFF_REQUIRED
  await assert.rejects(
    host.execute('browser.run', {
      runId: 'r-sens',
      name: 'browser_type',
      args: { target: 'e1', element: 'Password input', text: 'my-secret' },
    }),
    (err) => err?.code === 'HANDOFF_REQUIRED',
  );

  // Form fill containing CAPTCHA or password field must fail closed with HANDOFF_REQUIRED
  await assert.rejects(
    host.execute('browser.run', {
      runId: 'r-sens',
      name: 'browser_fill_form',
      args: { fields: [{ name: '图形验证码', type: 'textbox', ref: 'e2', value: '1234' }] },
    }),
    (err) => err?.code === 'HANDOFF_REQUIRED',
  );

  // Snapshot redacts sk-... token and flags sensitivePageDetected / handoffRecommended
  const snap = await host.execute('browser.run', { runId: 'r-sens', name: 'browser_snapshot', args: {} });
  assert.equal(snap.result.sensitivePageDetected, true);
  assert.equal(snap.result.handoffRecommended, true);
  assert.doesNotMatch(snap.result.content[0].text, /sk-secret1234567890abcdef/);
  assert.match(snap.result.content[0].text, /\[REDACTED\]/);

  host.finish('r-sens');
});

test('Phase 3: screenshot resource registration handles explicit & auto-generated filenames and fails loudly on registration error', async () => {
  const tmpDir = await mkdtemp(path.join(os.tmpdir(), 'dv-shot-stage-'));
  try {
    const fakeTabs = createFakeTabs([{ id: 'tab-1', url: 'https://app.example/', title: 'App' }]);
    const saved = [];
    let shouldFailSave = false;
    const fakeImages = {
      async save(chatId, bytes, filename) {
        if (shouldFailSave) throw new Error('disk full');
        const id = `img-${saved.length + 1}`;
        saved.push({ chatId, filename, bytes: bytes.length, id });
        return { id, width: 100, height: 80, modelWidth: 100, modelHeight: 80 };
      },
    };
    const host = new DesktopHost(fakeTabs, () => {}, () => {}, () => false, undefined, undefined, () => true, fakeImages);
    const pngBytes = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
    await writeFile(path.join(tmpDir, 'auto-page-01.png'), pngBytes);
    await writeFile(path.join(tmpDir, 'named.png'), pngBytes);

    let mode = 'auto';
    host.setBrowserProvider({
      id: 'playwright',
      name: 'Playwright MCP',
      version: '0.0.88',
      status: 'ready',
      connect: async () => {},
      listTools: async () => [],
      getRunOutputDir: () => tmpDir,
      call: async () => {
        if (mode === 'auto') {
          return {
            source: 'official_playwright_mcp',
            tool: 'browser_take_screenshot',
            content: [{ type: 'text', text: 'Saved screenshot to auto-page-01.png' }],
          };
        }
        return {
          source: 'official_playwright_mcp',
          tool: 'browser_take_screenshot',
          content: [{ type: 'text', text: 'Saved screenshot to named.png' }],
        };
      },
      release: async () => {},
      dispose: async () => {},
    });
    host.register({ runId: 'r-shot', chatId: 'c-shot', tabId: 'tab-1' });

    // 1. Auto-generated filename discovered from MCP text inside runOutputDir
    const autoRes = await host.execute('browser.run', { runId: 'r-shot', name: 'browser_take_screenshot', args: { scale: 'css' } });
    assert.equal(autoRes.result.attachmentId, 'img-1');
    assert.equal(autoRes.result.tabId, 'tab-1');
    assert.equal(saved[0].filename, 'auto-page-01.png');

    // 2. Explicit filename inside runOutputDir
    mode = 'named';
    const namedRes = await host.execute('browser.run', {
      runId: 'r-shot',
      name: 'browser_take_screenshot',
      args: { scale: 'css', filename: 'named.png' },
    });
    assert.equal(namedRes.result.attachmentId, 'img-2');
    assert.equal(saved[1].filename, 'named.png');

    // 3. Registration failure must NOT silently succeed
    shouldFailSave = true;
    await assert.rejects(
      host.execute('browser.run', {
        runId: 'r-shot',
        name: 'browser_take_screenshot',
        args: { scale: 'css', filename: 'named.png' },
      }),
      (err) => err?.code === 'SCREENSHOT_REGISTRATION_FAILED',
    );

    host.finish('r-shot');
  } finally {
    await rm(tmpDir, { recursive: true, force: true });
  }
});

test('Phase 4: browser_tabs(close) updates active target cleanly and reports NO_ACTIVE_TAB when none remain', async () => {
  const fakeTabs = createFakeTabs([{ id: 'tab-init', url: 'https://start.example/', title: 'Start' }]);
  const host = new DesktopHost(
    fakeTabs,
    () => {
      if (host.permission) host.answer(host.permission.id, 'once');
    },
    () => {},
    () => false,
  );
  host.setBrowserProvider({
    id: 'playwright',
    name: 'Playwright MCP',
    version: '0.0.88',
    status: 'ready',
    connect: async () => {},
    listTools: async () => [],
    call: async () => ({ content: [{ type: 'text', text: 'ok' }] }),
    release: async () => {},
    dispose: async () => {},
  });
  host.register({ runId: 'r-tabs', chatId: 'c-tabs', tabId: 'tab-init' });

  // Create an agent tab -> becomes active
  const created = await host.execute('browser.run', { runId: 'r-tabs', name: 'browser_tabs', args: { action: 'new' } });
  const agentTabId = created.result.tabId;
  assert.equal(created.result.activeTabId, agentTabId);
  assert.equal(created.result.hasActiveTab, true);

  // Close initial user tab (critical confirmation granted above) -> active remains agentTabId
  const closeInit = await host.execute('browser.run', {
    runId: 'r-tabs',
    name: 'browser_tabs',
    args: { action: 'close', tabId: 'tab-init' },
  });
  assert.equal(closeInit.result.closedTabId, 'tab-init');
  assert.equal(closeInit.result.activeTabId, agentTabId);
  assert.equal(closeInit.result.hasActiveTab, true);

  // Close the last remaining agent tab -> active becomes null / hasActiveTab: false (NOT dead tab-init!)
  const closeLast = await host.execute('browser.run', {
    runId: 'r-tabs',
    name: 'browser_tabs',
    args: { action: 'close' },
  });
  assert.equal(closeLast.result.closedTabId, agentTabId);
  assert.equal(closeLast.result.activeTabId, null);
  assert.equal(closeLast.result.hasActiveTab, false);
  assert.equal(closeLast.result.tabs.length, 0);

  // Subsequent tab-scoped tool returns explicit NO_ACTIVE_TAB
  await assert.rejects(
    host.execute('browser.run', { runId: 'r-tabs', name: 'browser_snapshot', args: {} }),
    (err) => err?.code === 'NO_ACTIVE_TAB',
  );

  // Creating a new tab restores an active target
  const reopened = await host.execute('browser.run', { runId: 'r-tabs', name: 'browser_tabs', args: { action: 'new' } });
  assert.equal(reopened.result.hasActiveTab, true);
  assert.ok(reopened.result.activeTabId);

  host.finish('r-tabs');
});

test('Phase 5: BuiltinMcpRegistry routes main & worker calls via callTool and tracks sync confirmation/failure', async () => {
  const fakeTabs = createFakeTabs([{ id: 'tab-1', url: 'https://one.example/', title: 'One' }]);
  const host = new DesktopHost(fakeTabs, () => {}, () => {}, () => false, undefined, undefined, () => true);

  const callToolInvocations = [];
  const origCallTool = host.builtinMcp.callTool.bind(host.builtinMcp);
  host.builtinMcp.callTool = async (id, context, name, args, signal, options) => {
    callToolInvocations.push({ id, runId: context.runId, name });
    return origCallTool(id, context, name, args, signal, options);
  };

  host.setBrowserProvider({
    id: 'playwright',
    name: 'Playwright MCP',
    version: '0.0.88',
    status: 'ready',
    connect: async () => {},
    listTools: async () => [{ name: 'browser_snapshot', inputSchema: { type: 'object', properties: {} } }],
    reconnect: async () => [{ name: 'browser_snapshot', inputSchema: { type: 'object', properties: {} } }],
    call: async () => ({ source: 'official_playwright_mcp', content: [{ type: 'text', text: 'body text' }] }),
    release: async () => {},
    dispose: async () => {},
  });

  host.register({ runId: 'r-mcp', chatId: 'c-mcp', tabId: 'tab-1' });
  await host.execute('browser.run', { runId: 'r-mcp', name: 'browser_snapshot', args: {} });

  host.setResearchScope('r-mcp', ['https://one.example']);
  await host.execute('tab.createIsolated', { runId: 'r-mcp:worker:w1' });
  await host.execute('browser.run', { runId: 'r-mcp:worker:w1', name: 'browser_navigate', args: { url: 'https://one.example/doc' } });
  await host.execute('browser.run', { runId: 'r-mcp:worker:w1', name: 'browser_snapshot', args: {} });

  assert.deepEqual(callToolInvocations, [
    { id: 'playwright', runId: 'r-mcp', name: 'browser_snapshot' },
    { id: 'playwright', runId: 'r-mcp:worker:w1', name: 'browser_navigate' },
    { id: 'playwright', runId: 'r-mcp:worker:w1', name: 'browser_snapshot' },
  ]);

  // Verify BuiltinMcpRegistry sync status tracking & listener error capture on reconnect
  const reg = new BuiltinMcpRegistry();
  reg.register({
    id: 'playwright',
    name: 'Playwright MCP',
    version: '0.0.88',
    status: 'ready',
    connect: async () => {},
    listTools: async () => [{ name: 'browser_snapshot', inputSchema: {} }],
    reconnect: async () => [{ name: 'browser_snapshot', inputSchema: {} }],
    call: async () => ({}),
    release: async () => {},
    dispose: async () => {},
  });
  reg.onToolsUpdated(async () => {
    throw new Error('backend unavailable');
  });
  await reg.reconnect('playwright');
  const failedSnap = reg.getStatus('playwright');
  assert.equal(failedSnap.syncStatus, 'sync_failed');
  assert.match(failedSnap.lastSyncError, /backend unavailable/);

  reg.markSynced('playwright', 1);
  const okSnap = reg.getStatus('playwright');
  assert.equal(okSnap.syncStatus, 'synced');
  assert.equal(okSnap.syncedToolCount, 1);

  host.finish('r-mcp');
});

test('Phase 3: unified ToolCapabilities embeds trusted descriptors and fails closed for unknown dynamic tools', () => {
  const catalog = buildUnifiedBrowserCatalog([
    { name: 'browser_snapshot', description: 'Snapshot', inputSchema: { type: 'object', properties: {} } },
    { name: 'browser_file_upload', description: 'Upload', inputSchema: { type: 'object', properties: {} } },
    { name: 'browser_future_unknown_tool', description: 'Future', inputSchema: { type: 'object', properties: {} } },
  ]);
  const byName = new Map(catalog.map((t) => [t.function.name, t]));

  assert.equal(byName.get('browser_snapshot').capabilities.access, 'read');
  assert.equal(byName.get('browser_snapshot').capabilities.workerAllowed, true);
  assert.equal(byName.get('browser_snapshot').capabilities.evidenceEligible, true);

  assert.equal(byName.get('browser_file_upload').capabilities.confirmation, 'critical');
  assert.equal(byName.get('browser_file_upload').capabilities.fileAccess, 'upload');

  const unknownCaps = byName.get('browser_future_unknown_tool').capabilities;
  assert.equal(unknownCaps.access, 'unknown');
  assert.equal(unknownCaps.mutatesPage, true);
  assert.equal(unknownCaps.workerAllowed, false);
  assert.equal(unknownCaps.confirmation, 'critical');
  assert.equal(unknownCaps.evidenceEligible, false);
  assert.equal(unknownCaps.deferred, true);

  assert.deepEqual(getBrowserToolCapabilities('browser_future_unknown_tool'), unknownCaps);
  for (const legacy of ['browser_eval', 'browser_read', 'browser_screenshot', 'browser_open', 'browser_select', 'browser_upload_file', 'browser_prepare_image']) {
    assert.equal(byName.has(legacy), false, `legacy tool ${legacy} must not appear in unified catalog`);
  }
});
