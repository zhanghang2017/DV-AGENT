import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import readline from 'node:readline';
import electron from 'electron';
import { DesktopHost } from '../dist/desktop/host.js';
import {
  BrowserMcpHost,
  captureScreenshotFallbackViaCdp,
  classifyPlaywrightFailureStage,
  createEvaluateReadOnlyProbe,
} from '../dist/desktop/browser-mcp-host.js';

const PNG_MAGIC = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

function startFixtureServer() {
  return new Promise((resolve, reject) => {
    const server = createServer((req, res) => {
      const url = new URL(req.url || '/', 'http://127.0.0.1');
      res.setHeader('Content-Type', 'text/html; charset=utf-8');
      if (url.pathname === '/same-url') {
        res.end(`<!doctype html><title>Shared URL Page</title>
          <h1 id="heading">Shared URL Page</h1>
          <input id="note" aria-label="Session Note" type="text" value="" />
          <button id="save-token" onclick="localStorage.setItem('session_token', document.getElementById('note').value); document.getElementById('token-out').textContent = localStorage.getItem('session_token') || '';">Save Token</button>
          <div id="token-out"></div>
          <input id="file-input" aria-label="Upload File" type="file" />
          <div id="file-result"></div>
          <script>
            document.getElementById('token-out').textContent = localStorage.getItem('session_token') || '';
            document.getElementById('file-input').addEventListener('change', async (e) => {
              const f = e.target.files && e.target.files[0];
              if (f) document.getElementById('file-result').textContent = f.name + ':' + (await f.text());
            });
          </script>`);
        return;
      }
      res.end('<!doctype html><title>Blank</title><h1>Blank</h1>');
    });
    server.once('error', reject);
    server.listen(0, () => resolve(server));
  });
}

function launchElectronHarness(profileDir) {
  return new Promise((resolve, reject) => {
    const env = { ...process.env, DV_AGENT_DATA_DIR: profileDir, DV_AGENT_TEST_CDP_PORT: '0' };
    delete env.ELECTRON_RUN_AS_NODE;
    const child = spawn(
      electron,
      ['--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', path.resolve('tests/helpers/playwright-electron-harness.cjs')],
      { env, stdio: ['ignore', 'pipe', 'pipe', 'ipc'], windowsHide: true },
    );

    let wsEndpoint = '';
    let readyInfo = null;
    let settled = false;
    const pending = new Map();
    let seq = 0;

    const tryResolve = () => {
      if (!settled && wsEndpoint && readyInfo) {
        settled = true;
        resolve({
          child,
          wsEndpoint,
          readyInfo,
          call(cmd, params = {}) {
            return new Promise((res, rej) => {
              const id = ++seq;
              pending.set(id, { res, rej });
              child.send({ id, cmd, params });
            });
          },
        });
      }
    };

    child.on('message', (msg) => {
      if (!msg || typeof msg !== 'object') return;
      if (msg.ready) { readyInfo = msg; tryResolve(); return; }
      if (msg.id && pending.has(msg.id)) {
        const { res, rej } = pending.get(msg.id);
        pending.delete(msg.id);
        if (msg.ok) res(msg.result); else rej(new Error(msg.error));
      }
    });

    const stderrRl = readline.createInterface({ input: child.stderr });
    stderrRl.on('line', (line) => {
      const m = line.match(/DevTools listening on (ws:\/\/127\.0\.0\.1:\d+\/devtools\/browser\/[^\s]+)/);
      if (m) { wsEndpoint = m[1]; tryResolve(); }
    });

    child.once('error', (err) => { if (!settled) { settled = true; reject(err); } });
    child.once('exit', (code) => {
      for (const { rej } of pending.values()) rej(new Error(`Electron exited early: ${code}`));
      pending.clear();
      if (!settled) { settled = true; reject(new Error(`Electron exited before ready: ${code}`)); }
    });
  });
}

function getText(result) {
  return (result?.content || []).filter((c) => c.type === 'text').map((c) => c.text).join('\n');
}

function extractRef(snapshotText, pattern) {
  for (const line of snapshotText.split(/\r?\n/)) {
    if (pattern.test(line)) {
      const m = line.match(/\[ref=([^\]]+)\]/);
      if (m) return m[1];
    }
  }
  return null;
}

test('Phase 1.1: Policy boundaries - blocked unsafe tool, shared read-only tab, stale revision during auth wait', async () => {
  await mkdir('artifacts', { recursive: true });
  const tmpDir = await mkdtemp(path.resolve('artifacts/mcp-host-p1-policy-'));
  let providerCalls = 0;

  try {
    const tabMain = { id: 'tab-main', url: 'https://a.example/app', revision: 1, hidden: false, view: { webContents: { getURL: () => 'https://a.example/app', isDestroyed: () => false } } };
    const tabShared = { id: 'tab-shared', url: 'https://b.example/doc', revision: 1, hidden: false, view: { webContents: { getURL: () => 'https://b.example/doc', isDestroyed: () => false } } };
    const tabOther = { id: 'tab-other', url: 'https://c.example/secret', revision: 1, hidden: false, view: { webContents: { getURL: () => 'https://c.example/secret', isDestroyed: () => false } } };
    const tabsMap = new Map([[tabMain.id, tabMain], [tabShared.id, tabShared], [tabOther.id, tabOther]]);
    const tabsProxy = {
      items: [tabMain, tabShared, tabOther],
      active: tabMain.id,
      get(id) {
        const found = tabsMap.get(id);
        if (!found) throw new Error('目标标签已关闭');
        return found;
      },
      async getCdpTargetId(id) { return `target-${id}`; },
    };

    const mcpHost = new BrowserMcpHost({
      tabs: tabsProxy,
      endpoint: 'http://127.0.0.1:1',
      outputDir: path.join(tmpDir, 'out'),
    });

    // 1. Catalog excludes browser_run_code_unsafe by default
    const host = new DesktopHost(tabsProxy, () => {}, () => {}, () => false, undefined, undefined, () => false);
    host.setBrowserProvider(mcpHost);

    const { tools } = await host.execute('browser.listTools', {});
    assert.ok(tools.length >= 20, `Expected official tools, got ${tools.length}`);
    assert.equal(tools.some((t) => t.name === 'browser_run_code_unsafe'), false, 'browser_run_code_unsafe must be excluded by default');
    assert.equal(tools.some((t) => t.name === 'browser_click'), true);

    // Replace with counting mock provider for policy checks (verifying zero calls on rejected operations)
    host.setBrowserProvider({
      async listTools() { return tools; },
      async call(_target, name, _args, _signal, ctx) {
        ctx?.verifyTarget?.();
        providerCalls++;
        return { source: 'official_playwright_mcp', tool: name, executionState: 'completed', content: [{ type: 'text', text: 'ok' }] };
      },
      async release() {},
      invalidateTab() {},
    });

    host.register({
      runId: 'run-1',
      chatId: 'chat-1',
      tabId: tabMain.id,
      profileId: 'persist:profile-a',
      sharedTabGrants: [{ id: tabShared.id, grantedOrigin: 'https://b.example' }],
    });

    // 2. browser_run_code_unsafe rejected before execution
    await assert.rejects(
      host.execute('browser.run', { runId: 'run-1', name: 'browser_run_code_unsafe', args: { code: '1+1' } }),
      (err) => err.code === 'TOOL_BLOCKED_BY_POLICY' && err.executionStarted === false && err.phase === 'not_started',
    );

    // 3. Shared read-only tab blocks browser_evaluate
    await assert.rejects(
      host.execute('browser.run', { runId: 'run-1', name: 'browser_evaluate', args: { tabId: tabShared.id, function: '() => 1' } }),
      (err) => err.code === 'EVAL_TAB_FORBIDDEN' && err.executionStarted === false && err.phase === 'not_started',
    );

    // 4. Unauthorized tab blocks browser_snapshot
    await assert.rejects(
      host.execute('browser.run', { runId: 'run-1', name: 'browser_snapshot', args: { tabId: tabOther.id } }),
      /未授权|失效/,
    );

    // 5. Navigation during authorization wait triggers STALE_PAGE_REVISION before MCP dispatch
    const pendingCall = host.execute('browser.run', { runId: 'run-1', name: 'browser_click', args: { target: 'e1' } });
    let perm;
    for (let i = 0; i < 50; i++) {
      perm = host.permissionFor(tabMain.id, 'chat-1');
      if (perm) break;
      await new Promise((r) => setTimeout(r, 10));
    }
    assert.ok(perm, 'Expected origin permission prompt');
    tabMain.revision = 2; // Simulate navigation while awaiting user approval
    host.answer(perm.id, 'once');

    await assert.rejects(
      pendingCall,
      (err) => err.code === 'STALE_PAGE_REVISION' && err.executionStarted === false && err.phase === 'not_started',
    );
    assert.equal(providerCalls, 0, 'Provider must never be invoked when policy or revision check fails');

    // 5b. Phase 2 security checks: file:// navigation, output filename traversal, isolatedContext, shared tab close
    await assert.rejects(
      host.execute('browser.run', { runId: 'run-1', name: 'browser_navigate', args: { url: 'file:///C:/Windows/win.ini' } }),
      (err) => err.code === 'FORBIDDEN_URL_SCHEME' && err.executionStarted === false,
    );
    await assert.rejects(
      host.execute('browser.run', { runId: 'run-1', name: 'browser_take_screenshot', args: { filename: '../escape.png' } }),
      (err) => err.code === 'INVALID_OUTPUT_FILENAME' && err.executionStarted === false,
    );
    await assert.rejects(
      host.execute('browser.run', { runId: 'run-1', name: 'browser_tabs', args: { action: 'new', isolatedContext: true } }),
      (err) => err.code === 'FORBIDDEN_ISOLATED_CONTEXT' && err.executionStarted === false,
    );
    await assert.rejects(
      host.execute('browser.run', { runId: 'run-1', name: 'browser_tabs', args: { action: 'close', tabId: tabShared.id } }),
      (err) => err.code === 'TAB_CLOSE_FORBIDDEN' && err.executionStarted === false,
    );

    // 5c. Phase 2 sensitive data redaction on official MCP snapshot/network outputs
    host.setBrowserProvider({
      async listTools() { return tools; },
      async call(_target, name) {
        return {
          source: 'official_playwright_mcp',
          tool: name,
          executionState: 'completed',
          content: [{ type: 'text', text: 'Authorization: Bearer secret_tok_123\nCookie: sid=xyz999\n"password":"my-password-42"' }],
        };
      },
      async release() {},
      invalidateTab() {},
    });
    const redactedRes = host.execute('browser.run', { runId: 'run-1', name: 'browser_network_requests', args: {} });
    let netPerm;
    for (let i = 0; i < 50; i++) {
      netPerm = host.permissionFor(tabMain.id, 'chat-1');
      if (netPerm) break;
      await new Promise((r) => setTimeout(r, 10));
    }
    if (netPerm) host.answer(netPerm.id, 'once');
    const netText = getText((await redactedRes).result);
    assert.equal(netText.includes('secret_tok_123'), false, 'Bearer token must be redacted');
    assert.equal(netText.includes('sid=xyz999'), false, 'Cookie must be redacted');
    assert.equal(netText.includes('my-password-42'), false, 'Password value must be redacted');

    host.finish('run-1');
    await mcpHost.dispose();
  } finally {
    await rm(tmpDir, { recursive: true, force: true, maxRetries: 15, retryDelay: 100 });
  }
});

test('Phase 1.2: Real Electron + DesktopHost + BrowserMcpHost concurrent profiles, screenshot staging, critical upload, cancel quarantine', { timeout: 60000 }, async (t) => {
  await mkdir('artifacts', { recursive: true });
  const profileDir = await mkdtemp(path.resolve('artifacts/mcp-host-p1-real-'));
  const uploadFile = path.join(profileDir, 'secret-upload.txt');
  await writeFile(uploadFile, 'critical-upload-content', 'utf8');

  const server = await startFixtureServer();
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  let harness;
  let mcpHost;

  try {
    harness = await launchElectronHarness(profileDir);
    const sameUrl = `${baseUrl}/same-url`;
    const tabA1 = await harness.call('createTab', { url: sameUrl, partition: 'persist:profile-a', activate: true });
    const tabA2 = await harness.call('createTab', { url: sameUrl, partition: 'persist:profile-a', activate: false });
    const tabB1 = await harness.call('createTab', { url: sameUrl, partition: 'persist:profile-b', hidden: true, activate: false });

    const tabMeta = new Map([
      [tabA1.tabId, { id: tabA1.tabId, url: sameUrl, title: 'Shared URL Page', revision: 1, hidden: false, view: { webContents: { getURL: () => sameUrl, isDestroyed: () => false } } }],
      [tabA2.tabId, { id: tabA2.tabId, url: sameUrl, title: 'Shared URL Page', revision: 1, hidden: false, view: { webContents: { getURL: () => sameUrl, isDestroyed: () => false } } }],
      [tabB1.tabId, { id: tabB1.tabId, url: sameUrl, title: 'Shared URL Page', revision: 1, hidden: true, view: { webContents: { getURL: () => sameUrl, isDestroyed: () => false } } }],
    ]);
    const tabsProxy = {
      items: [...tabMeta.values()],
      active: tabA1.tabId,
      get(id) {
        const found = tabMeta.get(id);
        if (!found) throw new Error('目标标签已关闭');
        return found;
      },
      async getCdpTargetId(id) {
        return (await harness.call('getTargetId', { tabId: id })).targetId;
      },
    };

    mcpHost = new BrowserMcpHost({
      tabs: tabsProxy,
      endpoint: harness.wsEndpoint,
      outputDir: path.join(profileDir, 'mcp-out'),
      disconnectWhenIdle: true,
    });

    const savedImages = [];
    const mockImages = {
      async save(chatId, bytes, name) {
        assert.ok(bytes.subarray(0, 8).equals(PNG_MAGIC), 'Staged screenshot must be valid PNG');
        const meta = { id: `img-${savedImages.length + 1}`, name, mimeType: 'image/png', bytes: bytes.length, width: 800, height: 600, modelWidth: 800, modelHeight: 600 };
        savedImages.push({ chatId, meta });
        return meta;
      },
    };

    const hostRef = { current: null };
    const host = new DesktopHost(tabsProxy, () => {
      const h = hostRef.current;
      if (!h) return;
      for (const p of h.pendingPermissions()) {
        if (p.scope.startsWith('browser-op:')) h.answer(p.id, 'once');
      }
    }, () => {}, () => false, undefined, undefined, () => true, mockImages);
    hostRef.current = host;
    host.setBrowserProvider(mcpHost);

    host.register({ runId: 'run-a', chatId: 'chat-a', tabId: tabA1.tabId, profileId: 'persist:profile-a' });
    host.register({ runId: 'run-b', chatId: 'chat-b', tabId: tabB1.tabId, profileId: 'persist:profile-b' });

    // 1. Scoped browser_tabs(list) sees ONLY authorized tab per run
    const tabsA = getText((await host.execute('browser.run', { runId: 'run-a', name: 'browser_tabs', args: { action: 'list' } })).result);
    const tabsB = getText((await host.execute('browser.run', { runId: 'run-b', name: 'browser_tabs', args: { action: 'list' } })).result);
    assert.equal(tabsA.includes('DV-AGENT Shell'), false);
    assert.equal((tabsA.match(/Shared URL Page/g) || []).length, 1);
    assert.equal(tabsB.includes('DV-AGENT Shell'), false);
    assert.equal((tabsB.match(/Shared URL Page/g) || []).length, 1);

    // 2. Concurrent writes across Profile A (foreground) and Profile B (hidden background)
    const snapA = getText((await host.execute('browser.run', { runId: 'run-a', name: 'browser_snapshot', args: {} })).result);
    const snapB = getText((await host.execute('browser.run', { runId: 'run-b', name: 'browser_snapshot', args: {} })).result);
    const noteRefA = extractRef(snapA, /textbox "Session Note"/i);
    const saveRefA = extractRef(snapA, /button "Save Token"/i);
    const fileRefA = extractRef(snapA, /Upload File/i);
    const noteRefB = extractRef(snapB, /textbox "Session Note"/i);
    const saveRefB = extractRef(snapB, /button "Save Token"/i);
    assert.ok(noteRefA && saveRefA && fileRefA && noteRefB && saveRefB);

    await Promise.all([
      (async () => {
        await host.execute('browser.run', { runId: 'run-a', name: 'browser_type', args: { target: noteRefA, text: 'p1-token-a', submit: false } });
        await host.execute('browser.run', { runId: 'run-a', name: 'browser_click', args: { target: saveRefA } });
      })(),
      (async () => {
        await host.execute('browser.run', { runId: 'run-b', name: 'browser_type', args: { target: noteRefB, text: 'p1-token-b', submit: false } });
        await host.execute('browser.run', { runId: 'run-b', name: 'browser_click', args: { target: saveRefB } });
      })(),
    ]);

    // 3. Screenshot returns trusted envelope + stages attachmentId
    const shotRes = (await host.execute('browser.run', { runId: 'run-a', name: 'browser_take_screenshot', args: { scale: 'css' } })).result;
    assert.equal(shotRes.source, 'official_playwright_mcp');
    assert.equal(shotRes.executionState, 'completed');
    assert.equal(shotRes.attachmentId, 'img-1');
    assert.equal(savedImages.length, 1);

    // 4. browser_file_upload requires critical confirmation even in full_access mode
    await host.execute('browser.run', { runId: 'run-a', name: 'browser_click', args: { target: fileRefA } });
    const uploadPromise = host.execute('browser.run', { runId: 'run-a', name: 'browser_file_upload', args: { paths: [uploadFile] } });
    let uploadPerm;
    for (let i = 0; i < 100; i++) {
      uploadPerm = host.permissionFor(tabA1.tabId, 'chat-a');
      if (uploadPerm) break;
      await new Promise((r) => setTimeout(r, 20));
    }
    assert.ok(uploadPerm && uploadPerm.critical === true, 'browser_file_upload must require critical confirmation even in full_access mode');
    assert.ok(uploadPerm.detail.includes('sha256:'), 'upload confirmation must show staged file SHA-256 fingerprint');
    host.answer(uploadPerm.id, 'once');
    await uploadPromise;

    // All-tool sensitive output redaction (including browser_evaluate)
    const redactedEval = getText((await host.execute('browser.run', {
      runId: 'run-a',
      name: 'browser_evaluate',
      args: { function: '() => "Authorization: Bearer super-secret-jwt-token-12345"' },
    })).result);
    assert.equal(redactedEval.includes('super-secret-jwt-token-12345'), false, 'browser_evaluate output must be redacted');
    assert.ok(redactedEval.includes('[REDACTED]'));

    // browser_tabs contract: isolatedContext="default" allowed, non-default rejected
    const defaultCtxList = await host.execute('browser.run', {
      runId: 'run-a',
      name: 'browser_tabs',
      args: { action: 'list', isolatedContext: 'default' },
    });
    assert.equal(defaultCtxList.result.action, 'list');
    await assert.rejects(
      host.execute('browser.run', { runId: 'run-a', name: 'browser_tabs', args: { action: 'new', isolatedContext: 'sneaky' } }),
      (err) => err.code === 'FORBIDDEN_ISOLATED_CONTEXT',
    );

    const uploadVerifyRes = await host.execute('browser.run', {
      runId: 'run-a',
      name: 'browser_evaluate',
      args: { function: '() => document.getElementById("file-result").textContent' },
    });
    const uploadVerify = getText(uploadVerifyRes.result);
    assert.ok(uploadVerify.includes('secret-upload.txt:critical-upload-content'));
    // Real Electron CDP Isolated World probe: pure read-only eval must return trustedReadOnly: true
    assert.equal(uploadVerifyRes.result.trustedReadOnly, true, `expected trustedReadOnly: true on read-only DOM eval, got reason=${uploadVerifyRes.result.readOnlyProbeReason}`);

    // Real Electron CDP Isolated World probe: DOM mutation must fail-closed (not trustedReadOnly)
    const domMutRes = await host.execute('browser.run', {
      runId: 'run-a',
      name: 'browser_evaluate',
      args: { function: '() => { document.getElementById("heading").textContent = "Mutated Heading"; return "ok"; }' },
    });
    assert.notEqual(domMutRes.result.trustedReadOnly, true, 'DOM mutation eval must not be marked trustedReadOnly');

    // Real Electron CDP Isolated World probe: <canvas> pixel redraw must fail-closed (not trustedReadOnly)
    const canvasSetupRes = await host.execute('browser.run', {
      runId: 'run-a',
      name: 'browser_evaluate',
      args: { function: '() => { const c = document.createElement("canvas"); c.id = "ro-probe-canvas"; c.width = 64; c.height = 64; document.body.appendChild(c); return "added"; }' },
    });
    assert.notEqual(canvasSetupRes.result.trustedReadOnly, true);
    const canvasReadRes = await host.execute('browser.run', {
      runId: 'run-a',
      name: 'browser_evaluate',
      args: { function: '() => document.getElementById("ro-probe-canvas").width' },
    });
    assert.equal(canvasReadRes.result.trustedReadOnly, true, 'reading canvas dimensions without drawing must be trustedReadOnly');
    const canvasDrawRes = await host.execute('browser.run', {
      runId: 'run-a',
      name: 'browser_evaluate',
      args: { function: '() => { const ctx = document.getElementById("ro-probe-canvas").getContext("2d"); ctx.fillStyle = "#ff0000"; ctx.fillRect(0, 0, 64, 64); return "drawn"; }' },
    });
    assert.notEqual(canvasDrawRes.result.trustedReadOnly, true, 'canvas pixel draw must not be marked trustedReadOnly');

    // 5. Cancellation while async browser_evaluate is running -> 5-state lifecycle (outcome_unknown -> recovering -> idle)
    const slowEval = host.execute('browser.run', {
      runId: 'run-b',
      name: 'browser_evaluate',
      args: { function: '() => new Promise((r) => setTimeout(() => r("late-write"), 1200))' },
    });
    await new Promise((r) => setTimeout(r, 150));
    host.cancel('run-b');
    await assert.rejects(
      slowEval,
      (err) => err.code === 'EXECUTION_ABORTED_UNKNOWN' && err.phase === 'unknown' && err.executionState === 'unknown' && err.executionStarted === true,
    );
    assert.equal(mcpHost.isTabQuarantined(tabB1.tabId), true, 'Aborted in-flight tab must be quarantined until settled');
    assert.equal(mcpHost.getTabExecutionState(tabB1.tabId).state, 'outcome_unknown');
    // Reconnect must NOT clear quarantine on surviving tab
    await host.builtinMcp.reconnect('playwright');
    assert.equal(mcpHost.isTabQuarantined(tabB1.tabId), true, 'reconnect must preserve outcome_unknown quarantine');
    // Subsequent call must be rejected with TAB_QUARANTINED until explicitly recovered
    await assert.rejects(
      mcpHost.call({ runId: 'run-c', profileId: 'persist:profile-b', tabId: tabB1.tabId, pageRevision: 1 }, 'browser_click', { target: 'e1' }, new AbortController().signal),
      (err) => err.code === 'TAB_QUARANTINED' && err.phase === 'not_started',
    );
    mcpHost.beginTabRecovery(tabB1.tabId);
    assert.equal(mcpHost.getTabExecutionState(tabB1.tabId).state, 'recovering');
    mcpHost.completeTabRecovery(tabB1.tabId);
    assert.equal(mcpHost.getTabExecutionState(tabB1.tabId).state, 'idle');
    assert.equal(mcpHost.isTabQuarantined(tabB1.tabId), false, 'Trusted verification/handoff clears tab quarantine');

    // BuiltinMcpRegistry full API check
    assert.equal(host.builtinMcp.getStatus('playwright')?.id, 'playwright');
    let syncedCount = 0;
    const unsub = host.builtinMcp.onToolsUpdated((_id, tools) => { syncedCount = tools.length; });
    await host.builtinMcp.reconnect('playwright');
    unsub();
    assert.ok(syncedCount > 0, 'onToolsUpdated listener should receive refreshed catalog on reconnect');

    // Finish runs & verify Electron tabs, persistent logins survive, and runOutputDir is cleaned up
    const runAOutDir = mcpHost.getRunOutputDir('run-a');
    host.finish('run-a');
    host.finish('run-b');
    await new Promise((r) => setTimeout(r, 200));
    const { existsSync } = await import('node:fs');
    assert.equal(existsSync(runAOutDir), false, 'Per-run temporary outputDir must be cleaned up on finish/release');

    const state = await harness.call('inspectState');
    assert.equal(state.windowDestroyed, false);
    assert.equal(state.activeTabId, tabA1.tabId, 'Background operations must not steal foreground focus');
    const liveA1 = state.tabs.find((item) => item.tabId === tabA1.tabId);
    const liveA2 = state.tabs.find((item) => item.tabId === tabA2.tabId);
    const liveB1 = state.tabs.find((item) => item.tabId === tabB1.tabId);
    assert.equal(liveA1?.storageToken, 'p1-token-a');
    assert.equal(liveA2?.storageToken, 'p1-token-a'); // same partition localStorage, untouched DOM
    assert.equal(liveB1?.storageToken, 'p1-token-b');

    await harness.call('quit');
  } finally {
    if (mcpHost) await mcpHost.dispose().catch(() => {});
    if (harness && harness.child.exitCode === null) harness.child.kill('SIGKILL');
    server.closeAllConnections?.();
    server.close();
    await rm(profileDir, { recursive: true, force: true, maxRetries: 15, retryDelay: 100 });
  }
});

test('Phase 1.3: Read-only observation abort does not quarantine tab and browser_close enforces unified tab governance', async () => {
  await mkdir('artifacts', { recursive: true });
  const tmpDir = await mkdtemp(path.resolve('artifacts/mcp-host-p13-'));

  try {
    const tabInitial = { id: 'tab-init', url: 'https://a.example/home', title: 'Home', revision: 1, hidden: false, view: { webContents: { getURL: () => 'https://a.example/home', getTitle: () => 'Home', isDestroyed: () => false } } };
    const tabAgent = { id: 'tab-agent', url: 'https://a.example/work', title: 'Work', revision: 1, hidden: false, agentWork: true, view: { webContents: { getURL: () => 'https://a.example/work', getTitle: () => 'Work', isDestroyed: () => false } } };
    const tabShared = { id: 'tab-shared', url: 'https://b.example/doc', title: 'Shared', revision: 1, hidden: false, view: { webContents: { getURL: () => 'https://b.example/doc', getTitle: () => 'Shared', isDestroyed: () => false } } };

    const items = [tabInitial, tabAgent, tabShared];
    const closedTabs = [];
    const tabsProxy = {
      items,
      active: tabInitial.id,
      get(id) {
        const found = items.find((t) => t.id === id);
        if (!found) throw new Error('目标标签已关闭');
        return found;
      },
      create(url) {
        return tabAgent.id;
      },
      select(id) {
        tabsProxy.active = id;
      },
      close(id) {
        closedTabs.push(id);
        const idx = items.findIndex((t) => t.id === id);
        if (idx >= 0) items.splice(idx, 1);
      },
      async getCdpTargetId(id) {
        return `target-${id}`;
      },
    };

    // 1. Verify BrowserMcpHost.call with a read-only observation (browser_take_screenshot) aborted in-flight does NOT quarantine tab
    const fakePageListeners = new Map();
    const fakePage = {
      isClosed: () => false,
      context: () => ({
        pages: () => [fakePage],
        newCDPSession: async () => ({
          send: async () => ({ targetInfo: { targetId: 'target-tab-init' } }),
          detach: async () => {},
        }),
        on: () => {},
        once: () => {},
        addListener: () => {},
      }),
      once(ev, fn) {
        fakePageListeners.set(ev, fn);
      },
      off(ev) {
        fakePageListeners.delete(ev);
      },
    };
    const fakeBrowser = {
      isConnected: () => true,
      contexts: () => [fakePage.context()],
      on: () => {},
      once: () => {},
      off: () => {},
      close: async () => {},
    };

    const mcpHost = new BrowserMcpHost({
      tabs: tabsProxy,
      endpoint: 'http://127.0.0.1:1',
      outputDir: path.join(tmpDir, 'out'),
      connectOverCDP: async () => fakeBrowser,
    });
    // Stub getOrCreateSession to simulate an in-flight call waiting on AbortSignal
    mcpHost.getOrCreateSession = async (target, page, targetId) => ({
      key: `${target.runId}::${target.tabId}`,
      runId: target.runId,
      tabId: target.tabId,
      targetId,
      page,
      closed: false,
      server: { close: async () => {} },
      client: {
        close: async () => {},
        callTool: (_req, _schema, opts) => new Promise((_res, rej) => {
          opts?.signal?.addEventListener('abort', () => rej(Object.assign(new Error('aborted'), { name: 'AbortError' })), { once: true });
        }),
      },
    });

    const roController = new AbortController();
    const roCall = mcpHost.call(
      { runId: 'run-ro', profileId: 'p1', tabId: tabInitial.id, pageRevision: 1 },
      'browser_take_screenshot',
      { scale: 'css' },
      roController.signal,
    );
    await new Promise((r) => setTimeout(r, 40));
    roController.abort();
    await assert.rejects(
      roCall,
      (err) => err.code === 'ABORTED' && err.phase === 'failed',
    );
    assert.equal(mcpHost.isTabQuarantined(tabInitial.id), false, 'Aborted read-only observation must never quarantine the tab');
    assert.equal(mcpHost.getTabExecutionState(tabInitial.id).state, 'idle');

    // Confirm mutating call aborted in-flight STILL quarantines the tab
    const writeController = new AbortController();
    const writeCall = mcpHost.call(
      { runId: 'run-wr', profileId: 'p1', tabId: tabInitial.id, pageRevision: 1 },
      'browser_click',
      { target: 'e1' },
      writeController.signal,
    );
    await new Promise((r) => setTimeout(r, 40));
    writeController.abort();
    await assert.rejects(
      writeCall,
      (err) => err.code === 'EXECUTION_ABORTED_UNKNOWN' && err.phase === 'unknown',
    );
    assert.equal(mcpHost.isTabQuarantined(tabInitial.id), true, 'Aborted mutating call must still quarantine the tab');
    mcpHost.clearTabQuarantine(tabInitial.id);

    // 2. Verify browser_close routes through unified tab governance:
    //    - blocks shared_readonly tab (TAB_CLOSE_FORBIDDEN)
    //    - can close a quarantined agent tab and clears its quarantine
    //    - requires critical confirmation to close user's initial tab
    const host = new DesktopHost(tabsProxy, () => {}, () => {}, () => false, undefined, undefined, () => true);
    host.setBrowserProvider(mcpHost);
    host.register({
      runId: 'run-close',
      chatId: 'chat-close',
      tabId: tabInitial.id,
      profileId: 'p1',
      sharedTabGrants: [{ id: tabShared.id, grantedOrigin: 'https://b.example' }],
    });

    // Shared readonly tab cannot be closed via browser_close
    await assert.rejects(
      host.execute('browser.run', { runId: 'run-close', name: 'browser_close', args: { tabId: tabShared.id } }),
      (err) => err.code === 'TAB_CLOSE_FORBIDDEN' && err.executionStarted === false,
    );

    // Quarantine agent tab via a simulated aborted write, then verify browser_close closes it and lifts quarantine
    const activeRun = host.active;
    activeRun.agentTabs.add(tabAgent.id);
    activeRun.target.tabId = tabAgent.id;
    mcpHost.markTabOutcomeUnknown(tabAgent.id, 'run-close', 'browser_evaluate', 'aborted', Date.now());
    assert.equal(mcpHost.isTabQuarantined(tabAgent.id), true);

    const closedAgent = await host.execute('browser.run', { runId: 'run-close', name: 'browser_close', args: {} });
    assert.equal(closedAgent.result.tool, 'browser_close');
    assert.equal(closedAgent.result.closedTabId, tabAgent.id);
    assert.equal(closedAgent.tabId, tabInitial.id);
    assert.equal(mcpHost.isTabQuarantined(tabAgent.id), false, 'browser_close must lift quarantine on closed agent tab');
    assert.deepEqual(closedTabs, [tabAgent.id]);

    // Closing user's initial tab via browser_close requires critical confirmation even in full_access mode
    const closeInitPromise = host.execute('browser.run', { runId: 'run-close', name: 'browser_close', args: {} });
    let closePerm;
    for (let i = 0; i < 50; i++) {
      closePerm = host.permissionFor(tabInitial.id, 'chat-close');
      if (closePerm) break;
      await new Promise((r) => setTimeout(r, 10));
    }
    assert.ok(closePerm && closePerm.critical === true, 'Closing user initial tab via browser_close must require critical confirmation');
    host.answer(closePerm.id, 'deny');
    await assert.rejects(closeInitPromise, /拒绝/);
    assert.equal(items.some((t) => t.id === tabInitial.id), true, 'Denied close must keep user initial tab intact');

    host.finish('run-close');
    await mcpHost.dispose();
  } finally {
    await rm(tmpDir, { recursive: true, force: true, maxRetries: 15, retryDelay: 100 });
  }
});

test('Phase 1.4: Playwright failure stage classification distinguishes fonts, animations, close, cancel, and timeout without bypassing official MCP', () => {
  assert.equal(
    classifyPlaywrightFailureStage('TimeoutError: page.screenshot: Timeout 15000ms exceeded.\n  - waiting for fonts to load...\n  - fonts loaded'),
    'post_fonts_render_timeout',
  );
  assert.equal(
    classifyPlaywrightFailureStage('TimeoutError: page.screenshot: Timeout 15000ms exceeded.\n  - waiting for fonts to load...'),
    'waiting_for_fonts',
  );
  assert.equal(
    classifyPlaywrightFailureStage('TimeoutError: waiting for element to be stable / animation'),
    'waiting_for_animations',
  );
  assert.equal(
    classifyPlaywrightFailureStage('Target page, context or browser has been closed', { pageClosed: true }),
    'page_closed',
  );
  assert.equal(
    classifyPlaywrightFailureStage('Aborted', { aborted: true }),
    'cancelled',
  );
  assert.equal(
    classifyPlaywrightFailureStage('TimeoutError: page.screenshot: Timeout 15000ms exceeded.'),
    'timeout',
  );
});

test('Phase 1.4b: captureScreenshotFallbackViaCdp captures frame via CDP and detaches session on timeout', async () => {
  let detached = false;
  let capturedParams = null;
  const fakePage = {
    isClosed: () => false,
    context: () => ({
      newCDPSession: async () => ({
        send: async (method, params) => {
          assert.equal(method, 'Page.captureScreenshot');
          capturedParams = params;
          return { data: 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=' };
        },
        detach: async () => {
          detached = true;
        },
      }),
    }),
  };
  const fallback = await captureScreenshotFallbackViaCdp(fakePage, { fullPage: true }, 'post_fonts_render_timeout');
  assert.ok(fallback && Array.isArray(fallback.content));
  assert.deepEqual(capturedParams, { format: 'png', captureBeyondViewport: true });
  assert.equal(detached, true, 'CDP session must be detached after capture');
  const img = fallback.content.find((b) => b.type === 'image');
  assert.equal(img.mimeType, 'image/png');
  assert.ok(img.data.length > 10);
});

test('Phase 1.5: createEvaluateReadOnlyProbe uses isolated CDP world and fails closed on mutations or errors', async () => {
  const sentMethods = [];
  let detached = false;
  let postTrusted = true;
  const makeFakePage = ({ preUnreadable = false, postOk = true, throwPost = false } = {}) => ({
    isClosed: () => false,
    context: () => ({
      newCDPSession: async () => ({
        send: async (method, params) => {
          sentMethods.push({ method, params });
          if (method === 'Page.getFrameTree') {
            return { frameTree: { frame: { id: 'frame-main' } } };
          }
          if (method === 'Page.createIsolatedWorld') {
            assert.equal(params.frameId, 'frame-main');
            assert.equal('grantUniveralAccess' in params, false);
            return { executionContextId: 42 };
          }
          if (method === 'Runtime.evaluate') {
            assert.equal(params.contextId, 42);
            if (!params.awaitPromise) {
              return { result: { value: { ok: true, unreadable: preUnreadable, reason: preUnreadable ? 'unreadable_canvas' : '' } } };
            }
            if (throwPost) throw new Error('isolated world destroyed');
            return { result: { value: { ok: postOk, trustedReadOnly: postTrusted, reason: postTrusted ? undefined : 'dom_mutated' } } };
          }
          throw new Error(`unexpected CDP method: ${method}`);
        },
        detach: async () => {
          detached = true;
        },
      }),
    }),
  });

  // 1. Clean read-only evaluation -> returns { trustedReadOnly: true, probeMs } and detaches CDP session
  const probe1 = await createEvaluateReadOnlyProbe(makeFakePage());
  assert.ok(probe1);
  const res1 = await probe1.verifyReadOnly();
  assert.equal(res1.trustedReadOnly, true);
  assert.equal(typeof res1.probeMs, 'number');
  assert.equal(detached, true);
  await probe1.dispose(); // idempotent dispose

  // 2. Mutation detected in post-probe -> returns { trustedReadOnly: false, reason: 'dom_mutated', probeMs }
  detached = false;
  postTrusted = false;
  const probe2 = await createEvaluateReadOnlyProbe(makeFakePage());
  assert.ok(probe2);
  const res2 = await probe2.verifyReadOnly();
  assert.equal(res2.trustedReadOnly, false);
  assert.equal(res2.reason, 'dom_mutated');
  assert.equal(typeof res2.probeMs, 'number');
  assert.equal(detached, true);

  // 3. Unreadable canvas in pre-probe -> returns disposable degraded probe (never null) and detaches immediately
  detached = false;
  const probe3 = await createEvaluateReadOnlyProbe(makeFakePage({ preUnreadable: true }));
  assert.ok(probe3);
  assert.equal(detached, true);
  const res3 = await probe3.verifyReadOnly();
  assert.equal(res3.trustedReadOnly, false);
  assert.equal(res3.reason, 'unreadable_canvas');

  // 4. Error in post-probe -> fails closed ({ trustedReadOnly: false, reason: 'cdp_error' }) and detaches
  detached = false;
  postTrusted = true;
  const probe4 = await createEvaluateReadOnlyProbe(makeFakePage({ throwPost: true }));
  assert.ok(probe4);
  const res4 = await probe4.verifyReadOnly();
  assert.equal(res4.trustedReadOnly, false);
  assert.equal(res4.reason, 'cdp_error');
  assert.equal(detached, true);

  // 5. Closed page / missing context -> degraded probes with explicit reasons
  const probeClosed = await createEvaluateReadOnlyProbe({ isClosed: () => true });
  assert.equal((await probeClosed.verifyReadOnly()).reason, 'page_closed');
  const probeNoCtx = await createEvaluateReadOnlyProbe({ isClosed: () => false, context: () => null });
  assert.equal((await probeNoCtx.verifyReadOnly()).reason, 'no_cdp_session');

  // 6. Pre-probe timeout detaches late-arriving CDP session
  let lateDetached = false;
  let resolveLateSession;
  const latePage = {
    isClosed: () => false,
    context: () => ({
      newCDPSession: () => new Promise((resolve) => {
        resolveLateSession = resolve;
      }),
    }),
  };
  const probeTimeout = await createEvaluateReadOnlyProbe(latePage);
  assert.equal((await probeTimeout.verifyReadOnly()).reason, 'pre_probe_timeout');
  resolveLateSession({ detach: async () => { lateDetached = true; } });
  await new Promise((r) => setTimeout(r, 20));
  assert.equal(lateDetached, true);
});
