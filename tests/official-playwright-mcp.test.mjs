import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import readline from 'node:readline';
import electron from 'electron';
import { chromium } from 'playwright';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js';
import { InMemoryTransport } from '@modelcontextprotocol/sdk/inMemory.js';

const PNG_MAGIC = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
const OFFICIAL_MCP_CLI = path.resolve('node_modules/@playwright/mcp/cli.js');

function startFixtureServer() {
  return new Promise((resolve, reject) => {
    const server = createServer((req, res) => {
      const url = new URL(req.url || '/', 'http://127.0.0.1');
      const port = server.address().port;
      res.setHeader('Content-Type', 'text/html; charset=utf-8');

      if (url.pathname === '/iframe-same') {
        res.end(`<!doctype html><title>Same Origin Frame</title>
          <button id="same-frame-btn" onclick="window.__clicked=(window.__clicked||0)+1; this.textContent='Same Clicked '+window.__clicked">Same Frame Button</button>`);
        return;
      }

      if (url.pathname === '/iframe-cross') {
        res.end(`<!doctype html><title>Cross Origin Frame</title>
          <button id="cross-frame-btn" onclick="window.__crossClicked=(window.__crossClicked||0)+1; this.textContent='Cross Clicked '+window.__crossClicked">Cross Frame Button</button>`);
        return;
      }

      if (url.pathname === '/same-url') {
        res.end(`<!doctype html><title>Shared URL Page</title>
          <h1 id="heading">Shared URL Page</h1>
          <input id="note" aria-label="Session Note" type="text" value="" />
          <button id="save-token" onclick="localStorage.setItem('session_token', document.getElementById('note').value); document.getElementById('token-out').textContent = localStorage.getItem('session_token') || '';">Save Token</button>
          <div id="token-out"></div>
          <script>
            document.getElementById('token-out').textContent = localStorage.getItem('session_token') || '';
          </script>`);
        return;
      }

      if (url.pathname === '/popup') {
        res.end(`<!doctype html><title>Popup Target</title><div id="popup-marker">Popup Loaded</div>`);
        return;
      }

      res.end(`<!doctype html>
        <html lang="en">
        <head><meta charset="utf-8"><title>Official MCP Phase 0 Fixture</title></head>
        <body>
          <h1>Official MCP Fixture</h1>
          <form id="demo-form">
            <label for="name-input">Name</label>
            <input id="name-input" name="name" type="text" />
            <button id="submit-btn" type="submit">Submit Form</button>
          </form>
          <div id="form-result"></div>

          <div id="delayed-host"></div>

          <iframe id="frame-same" title="Same Origin Frame" src="/iframe-same" width="300" height="80"></iframe>
          <iframe id="frame-cross" title="Cross Origin Frame" src="http://localhost:${port}/iframe-cross" width="300" height="80"></iframe>

          <canvas id="draw-canvas" role="img" aria-label="Draw Canvas" width="200" height="100" style="border: 1px solid #333;"></canvas>
          <div id="canvas-clicks">0</div>

          <input id="file-input" aria-label="Upload File" type="file" />
          <div id="file-result"></div>

          <button id="open-popup" onclick="window.open('/popup', '_blank')">Open Popup</button>

          <script>
            document.getElementById('demo-form').addEventListener('submit', (e) => {
              e.preventDefault();
              document.getElementById('form-result').textContent = 'Submitted: ' + document.getElementById('name-input').value;
            });

            setTimeout(() => {
              const btn = document.createElement('button');
              btn.id = 'delayed-btn';
              btn.textContent = 'Delayed Action';
              btn.addEventListener('click', () => { btn.textContent = 'Delayed Done'; });
              document.getElementById('delayed-host').appendChild(btn);
            }, 250);

            const canvas = document.getElementById('draw-canvas');
            const ctx = canvas.getContext('2d');
            ctx.fillStyle = '#e0e0e0';
            ctx.fillRect(0, 0, 200, 100);
            let canvasCount = 0;
            canvas.addEventListener('click', () => {
              canvasCount += 1;
              ctx.fillStyle = '#0066cc';
              ctx.fillRect(10, 10, 40, 40);
              document.getElementById('canvas-clicks').textContent = String(canvasCount);
            });

            document.getElementById('file-input').addEventListener('change', async (e) => {
              const file = e.target.files && e.target.files[0];
              if (!file) return;
              const text = await file.text();
              document.getElementById('file-result').textContent = file.name + ':' + text;
            });

            window.__TEST_APP__ = {
              async compute(x) {
                await new Promise((r) => setTimeout(r, 20));
                return { ok: true, doubled: x * 2, nested: [1, 2, 3] };
              },
            };
          </script>
        </body>
        </html>`);
    });
    server.once('error', reject);
    server.listen(0, () => resolve(server));
  });
}

function launchElectronHarness(profileDir) {
  return new Promise((resolve, reject) => {
    const env = {
      ...process.env,
      DV_AGENT_DATA_DIR: profileDir,
      DV_AGENT_TEST_CDP_PORT: '0',
    };
    delete env.ELECTRON_RUN_AS_NODE;

    const child = spawn(
      electron,
      [
        '--remote-debugging-address=127.0.0.1',
        '--remote-debugging-port=0',
        path.resolve('tests/helpers/playwright-electron-harness.cjs'),
      ],
      {
        env,
        stdio: ['ignore', 'pipe', 'pipe', 'ipc'],
        windowsHide: true,
      },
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
      if (msg.ready) {
        readyInfo = msg;
        tryResolve();
        return;
      }
      if (msg.id && pending.has(msg.id)) {
        const { res, rej } = pending.get(msg.id);
        pending.delete(msg.id);
        if (msg.ok) res(msg.result);
        else rej(new Error(msg.error));
      }
    });

    const stderrLines = [];
    const stderrRl = readline.createInterface({ input: child.stderr });
    stderrRl.on('line', (line) => {
      stderrLines.push(line);
      const match = line.match(/DevTools listening on (ws:\/\/127\.0\.0\.1:\d+\/devtools\/browser\/[^\s]+)/);
      if (match) {
        wsEndpoint = match[1];
        tryResolve();
      }
    });

    child.once('error', (err) => {
      if (!settled) {
        settled = true;
        reject(err);
      }
    });

    child.once('exit', (code) => {
      for (const { rej } of pending.values()) {
        rej(new Error(`Electron harness exited early with code ${code}\n${stderrLines.slice(-15).join('\n')}`));
      }
      pending.clear();
      if (!settled) {
        settled = true;
        reject(new Error(`Electron harness exited before ready (code ${code})\n${stderrLines.slice(-15).join('\n')}`));
      }
    });
  });
}

async function listAllTools(client) {
  const all = [];
  let cursor;
  do {
    const res = await client.listTools(cursor ? { cursor } : undefined);
    all.push(...(res.tools || []));
    cursor = res.nextCursor;
  } while (cursor);
  return all;
}

function getTextContent(result) {
  return (result.content || [])
    .filter((item) => item.type === 'text')
    .map((item) => item.text)
    .join('\n');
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

async function findPageByTargetId(browser, expectedTargetId, timeoutMs = 5000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    for (const context of browser.contexts()) {
      for (const page of context.pages()) {
        if (page.isClosed()) continue;
        let cdp;
        try {
          cdp = await context.newCDPSession(page);
          const { targetInfo } = await cdp.send('Target.getTargetInfo');
          if (targetInfo?.targetId === expectedTargetId) return page;
        } catch {
          // ignore detaching pages
        } finally {
          if (cdp) await cdp.detach().catch(() => {});
        }
      }
    }
    await new Promise((r) => setTimeout(r, 60));
  }
  return null;
}

test('Phase 0.1: Official @playwright/mcp stdio standalone browser protocol & capabilities', { timeout: 60000 }, async (t) => {
  await mkdir('artifacts', { recursive: true });
  const tmpDir = await mkdtemp(path.resolve('artifacts/official-mcp-p0-'));
  const outputDir = path.join(tmpDir, 'out');
  const uploadFile = path.join(tmpDir, 'upload.txt');
  await mkdir(outputDir, { recursive: true });
  await writeFile(uploadFile, 'official-mcp-upload-payload', 'utf8');

  const server = await startFixtureServer();
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  let client;
  let transport;

  try {
    transport = new StdioClientTransport({
      command: process.execPath,
      args: [
        OFFICIAL_MCP_CLI,
        ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH ? ['--executable-path', process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH] : ['--browser', 'chrome']),
        '--headless',
        '--isolated',
        '--no-webmcp',
        '--image-responses', 'allow',
        '--output-dir', outputDir,
        '--allow-unrestricted-file-access',
      ],
      stderr: 'pipe',
    });
    client = new Client({ name: 'dv-agent-phase0-test', version: '0.1.0' }, { capabilities: {} });
    await client.connect(transport);

    // 1. Paginated tools/list
    const tools = await listAllTools(client);
    const toolNames = tools.map((item) => item.name).sort();
    t.diagnostic(`Official @playwright/mcp tool count: ${tools.length}`);
    t.diagnostic(`Tools: ${toolNames.join(', ')}`);
    assert.ok(toolNames.includes('browser_navigate'), 'Expected browser_navigate');
    assert.ok(toolNames.includes('browser_snapshot'), 'Expected browser_snapshot');
    assert.ok(toolNames.includes('browser_click'), 'Expected browser_click');
    assert.ok(toolNames.includes('browser_take_screenshot'), 'Expected browser_take_screenshot');
    assert.ok(toolNames.includes('browser_evaluate'), 'Expected browser_evaluate');
    assert.ok(toolNames.includes('browser_tabs'), 'Expected browser_tabs');
    assert.ok(toolNames.includes('browser_file_upload'), 'Expected browser_file_upload');

    // 2. Navigate & snapshot
    const navRes = await client.callTool({ name: 'browser_navigate', arguments: { url: `${baseUrl}/app` } });
    assert.notEqual(navRes.isError, true, `navigate failed: ${getTextContent(navRes)}`);
    let snapText = getTextContent(navRes);
    if (!snapText.includes('[ref=')) {
      const snapRes = await client.callTool({ name: 'browser_snapshot', arguments: {} });
      snapText = getTextContent(snapRes);
    }
    assert.ok(snapText.includes('Official MCP Fixture'), 'Snapshot should contain page heading');

    // 3. Normal form input & submit
    const nameRef = extractRef(snapText, /textbox "Name"/i);
    const submitRef = extractRef(snapText, /button "Submit Form"/i);
    assert.ok(nameRef && submitRef, `Expected refs for Name and Submit Form in:\n${snapText}`);

    const typeRes = await client.callTool({ name: 'browser_type', arguments: { target: nameRef, text: 'OfficialMCP', submit: false } });
    assert.notEqual(typeRes.isError, true, `browser_type failed: ${getTextContent(typeRes)}`);
    const clickRes = await client.callTool({ name: 'browser_click', arguments: { target: submitRef } });
    assert.notEqual(clickRes.isError, true, `browser_click failed: ${getTextContent(clickRes)}`);

    const formCheck = await client.callTool({
      name: 'browser_evaluate',
      arguments: { function: '() => document.getElementById("form-result").textContent' },
    });
    assert.ok(getTextContent(formCheck).includes('Submitted: OfficialMCP'), `Unexpected form result: ${getTextContent(formCheck)}`);

    // 4. Delayed DOM element
    await client.callTool({ name: 'browser_wait_for', arguments: { text: 'Delayed Action' } });
    const afterWaitSnap = getTextContent(await client.callTool({ name: 'browser_snapshot', arguments: {} }));
    const delayedRef = extractRef(afterWaitSnap, /button "Delayed Action"/i);
    assert.ok(delayedRef, 'Delayed button should appear in snapshot');
    const delayedClick = await client.callTool({ name: 'browser_click', arguments: { target: delayedRef } });
    assert.notEqual(delayedClick.isError, true, `delayed click failed: ${getTextContent(delayedClick)}`);
    const delayedCheck = await client.callTool({
      name: 'browser_evaluate',
      arguments: { function: '() => document.getElementById("delayed-btn").textContent' },
    });
    assert.ok(getTextContent(delayedCheck).includes('Delayed Done'));

    // 5. Same-origin & cross-origin iframes
    const sameFrameBtnRef = extractRef(afterWaitSnap, /button "Same Frame Button"/i);
    const crossFrameBtnRef = extractRef(afterWaitSnap, /button "Cross Frame Button"/i);
    t.diagnostic(`iframe refs: same=${sameFrameBtnRef}, cross=${crossFrameBtnRef}`);
    assert.ok(sameFrameBtnRef, 'Expected same-origin iframe button ref in official snapshot');
    assert.ok(crossFrameBtnRef, 'Expected cross-origin iframe button ref in official snapshot');
    const sameClick = await client.callTool({ name: 'browser_click', arguments: { target: sameFrameBtnRef } });
    assert.notEqual(sameClick.isError, true, `same iframe click failed: ${getTextContent(sameClick)}`);
    const crossClick = await client.callTool({ name: 'browser_click', arguments: { target: crossFrameBtnRef } });
    assert.notEqual(crossClick.isError, true, `cross iframe click failed: ${getTextContent(crossClick)}`);

    // 6. Canvas click
    const canvasRef = extractRef(afterWaitSnap, /Draw Canvas/i);
    assert.ok(canvasRef, 'Expected canvas ref');
    const canvasClick = await client.callTool({ name: 'browser_click', arguments: { target: canvasRef } });
    assert.notEqual(canvasClick.isError, true, `canvas click failed: ${getTextContent(canvasClick)}`);
    const canvasCheck = await client.callTool({
      name: 'browser_evaluate',
      arguments: { function: '() => document.getElementById("canvas-clicks").textContent' },
    });
    assert.ok(getTextContent(canvasCheck).includes('"1"'), `Canvas clicks check: ${getTextContent(canvasCheck)}`);

    // 7. Full-page & element screenshots (inline image + PNG verification)
    const fullShot = await client.callTool({ name: 'browser_take_screenshot', arguments: { fullPage: true, scale: 'css' } });
    assert.notEqual(fullShot.isError, true, `fullShot failed: ${getTextContent(fullShot)}`);
    const fullImage = (fullShot.content || []).find((c) => c.type === 'image');
    assert.ok(fullImage && fullImage.data, `Expected inline image content in fullPage screenshot; got types=${(fullShot.content || []).map((c) => c.type).join(',')}`);
    const fullBuf = Buffer.from(fullImage.data, 'base64');
    assert.ok(fullBuf.subarray(0, 8).equals(PNG_MAGIC), 'Full-page screenshot must decode to valid PNG');

    const elemShot = await client.callTool({ name: 'browser_take_screenshot', arguments: { target: canvasRef, scale: 'css' } });
    assert.notEqual(elemShot.isError, true, `elemShot failed: ${getTextContent(elemShot)}`);
    const elemImage = (elemShot.content || []).find((c) => c.type === 'image');
    assert.ok(elemImage && elemImage.data, 'Expected inline image content in element screenshot');

    // 8. File upload via file chooser
    const fileRef = extractRef(afterWaitSnap, /Upload File/i);
    assert.ok(fileRef, 'Expected file input ref');
    const fileClick = await client.callTool({ name: 'browser_click', arguments: { target: fileRef } });
    assert.notEqual(fileClick.isError, true, `file input click failed: ${getTextContent(fileClick)}`);
    const uploadRes = await client.callTool({ name: 'browser_file_upload', arguments: { paths: [uploadFile] } });
    assert.notEqual(uploadRes.isError, true, `upload failed: ${getTextContent(uploadRes)}`);
    const uploadCheck = await client.callTool({
      name: 'browser_evaluate',
      arguments: { function: '() => document.getElementById("file-result").textContent' },
    });
    assert.ok(getTextContent(uploadCheck).includes('upload.txt:official-mcp-upload-payload'));

    // 9. Async Promise + JSON evaluate
    const evalRes = await client.callTool({
      name: 'browser_evaluate',
      arguments: { function: 'async () => await window.__TEST_APP__.compute(21)' },
    });
    const evalText = getTextContent(evalRes);
    assert.ok(evalText.includes('"doubled": 42') || evalText.includes('"doubled":42'), `Unexpected async JSON eval: ${evalText}`);
  } finally {
    await client?.close().catch(() => {});
    await transport?.close().catch(() => {});
    server.closeAllConnections?.();
    server.close();
    await rm(tmpDir, { recursive: true, force: true, maxRetries: 15, retryDelay: 100 });
  }
});

test('Phase 0.2: Official @playwright/mcp CLI --cdp-endpoint vs Electron WebContentsView isolation audit', { timeout: 60000 }, async (t) => {
  await mkdir('artifacts', { recursive: true });
  const profileDir = await mkdtemp(path.resolve('artifacts/official-mcp-cdp-'));
  const server = await startFixtureServer();
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  let harness;
  let client;
  let transport;

  try {
    harness = await launchElectronHarness(profileDir);
    const sameUrl = `${baseUrl}/same-url`;
    const tabA1 = await harness.call('createTab', { url: sameUrl, partition: 'persist:profile-a', activate: true });
    const tabA2 = await harness.call('createTab', { url: sameUrl, partition: 'persist:profile-a', activate: false });
    const tabB1 = await harness.call('createTab', { url: sameUrl, partition: 'persist:profile-b', hidden: true, activate: false });

    assert.notEqual(tabA1.targetId, tabA2.targetId);
    assert.notEqual(tabA1.targetId, tabB1.targetId);

    transport = new StdioClientTransport({
      command: process.execPath,
      args: [
        OFFICIAL_MCP_CLI,
        '--cdp-endpoint', harness.wsEndpoint,
        '--no-webmcp',
        '--image-responses', 'allow',
        '--output-dir', path.join(profileDir, 'mcp-out'),
      ],
      stderr: 'pipe',
    });
    client = new Client({ name: 'dv-agent-cdp-audit', version: '0.1.0' }, { capabilities: {} });
    await client.connect(transport);

    const tabsRes = await client.callTool({ name: 'browser_tabs', arguments: { action: 'list' } });
    const tabsText = getTextContent(tabsRes);
    t.diagnostic(`Raw CLI --cdp-endpoint browser_tabs(list):\n${tabsText}`);

    // Verify our security/isolation finding: raw --cdp-endpoint exposes ALL Electron targets
    // (shell window + profile A tabs + profile B hidden tab) in one flat index list!
    const exposesShell = tabsText.includes('DV-AGENT Shell');
    const sameUrlCount = (tabsText.match(/Shared URL Page/g) || []).length;
    t.diagnostic(`Raw --cdp-endpoint exposesShell=${exposesShell}, sameUrlCount=${sameUrlCount}`);
    assert.equal(exposesShell, true, 'Expected raw --cdp-endpoint to expose Electron shell window (proving why raw CLI --cdp-endpoint violates isolation)');
    assert.equal(sameUrlCount, 3, 'Expected raw --cdp-endpoint to expose all 3 tabs across both profiles');

    await client.close();
    client = null;
    await harness.call('quit');
  } finally {
    await client?.close().catch(() => {});
    await transport?.close().catch(() => {});
    if (harness && harness.child.exitCode === null) harness.child.kill('SIGKILL');
    server.closeAllConnections?.();
    server.close();
    await rm(profileDir, { recursive: true, force: true, maxRetries: 15, retryDelay: 100 });
  }
});

test('Phase 0.3: Official @playwright/mcp createConnection with Host-scoped BrowserContext over Electron WebContentsView', { timeout: 60000 }, async (t) => {
  const { createConnection } = await import('@playwright/mcp');
  await mkdir('artifacts', { recursive: true });
  const profileDir = await mkdtemp(path.resolve('artifacts/official-mcp-scoped-'));
  const server = await startFixtureServer();
  const baseUrl = `http://127.0.0.1:${server.address().port}`;
  let harness;
  let browser;
  let clientA;
  let clientB;
  let mcpServerA;
  let mcpServerB;

  try {
    harness = await launchElectronHarness(profileDir);
    const sameUrl = `${baseUrl}/same-url`;
    const tabA1 = await harness.call('createTab', { url: sameUrl, partition: 'persist:profile-a', activate: true });
    const tabA2 = await harness.call('createTab', { url: sameUrl, partition: 'persist:profile-a', activate: false });
    const tabB1 = await harness.call('createTab', { url: sameUrl, partition: 'persist:profile-b', hidden: true, activate: false });

    browser = await chromium.connectOverCDP(harness.wsEndpoint);
    const rawContext = browser.contexts()[0];
    const pageA1 = await findPageByTargetId(browser, tabA1.targetId);
    const pageA2 = await findPageByTargetId(browser, tabA2.targetId);
    const pageB1 = await findPageByTargetId(browser, tabB1.targetId);
    assert.ok(pageA1 && pageA2 && pageB1);

    // Build a Host-scoped BrowserContext proxy that exposes ONLY the authorized Page(s) for a session.
    function createScopedContext(allowedPages) {
      const allowedSet = new Set(allowedPages);
      return new Proxy(rawContext, {
        get(target, prop, receiver) {
          if (prop === 'pages') return () => [...allowedSet].filter((p) => !p.isClosed());
          if (prop === 'newPage') return async () => { throw new Error('Tab creation is managed by DesktopHost'); };
          if (prop === 'close') return async () => { /* Never close user Electron BrowserContext */ };
          if (prop === 'on' || prop === 'addListener' || prop === 'once') {
            return (event, listener) => {
              if (event === 'page') {
                return target[prop](event, (p) => { if (allowedSet.has(p)) listener(p); });
              }
              return target[prop](event, listener);
            };
          }
          const value = Reflect.get(target, prop, target);
          return typeof value === 'function' ? value.bind(target) : value;
        },
      });
    }

    const mcpOutA = path.join(profileDir, 'mcp-out-a');
    const mcpOutB = path.join(profileDir, 'mcp-out-b');
    mcpServerA = await createConnection({ webmcp: false, imageResponses: 'allow', outputDir: mcpOutA }, async () => createScopedContext([pageA1]));
    mcpServerB = await createConnection({ webmcp: false, imageResponses: 'allow', outputDir: mcpOutB }, async () => createScopedContext([pageB1]));

    const [clientTransportA, serverTransportA] = InMemoryTransport.createLinkedPair();
    const [clientTransportB, serverTransportB] = InMemoryTransport.createLinkedPair();
    await mcpServerA.connect(serverTransportA);
    await mcpServerB.connect(serverTransportB);

    clientA = new Client({ name: 'dv-agent-scoped-a', version: '0.1.0' }, { capabilities: {} });
    clientB = new Client({ name: 'dv-agent-scoped-b', version: '0.1.0' }, { capabilities: {} });
    await clientA.connect(clientTransportA);
    await clientB.connect(clientTransportB);

    // Verify browser_tabs(list) in session A only sees pageA1 (1 tab, no shell, no tabA2, no tabB1)
    const tabsA = getTextContent(await clientA.callTool({ name: 'browser_tabs', arguments: { action: 'list' } }));
    const tabsB = getTextContent(await clientB.callTool({ name: 'browser_tabs', arguments: { action: 'list' } }));
    t.diagnostic(`Scoped session A tabs:\n${tabsA}`);
    t.diagnostic(`Scoped session B tabs:\n${tabsB}`);

    assert.equal(tabsA.includes('DV-AGENT Shell'), false, 'Scoped session A must NOT see shell window');
    assert.equal((tabsA.match(/Shared URL Page/g) || []).length, 1, 'Scoped session A must see exactly 1 authorized tab');
    assert.equal(tabsB.includes('DV-AGENT Shell'), false, 'Scoped session B must NOT see shell window');
    assert.equal((tabsB.match(/Shared URL Page/g) || []).length, 1, 'Scoped session B must see exactly 1 authorized tab');

    // Attempt out-of-scope tab select (index 1) must fail
    const badSelect = await clientA.callTool({ name: 'browser_tabs', arguments: { action: 'select', index: 1 } });
    assert.equal(badSelect.isError, true, 'Selecting unauthorized tab index must fail');

    // Concurrent writes on same-URL tabs across Profile A (foreground) and Profile B (hidden background)
    const snapA = getTextContent(await clientA.callTool({ name: 'browser_snapshot', arguments: {} }));
    const snapB = getTextContent(await clientB.callTool({ name: 'browser_snapshot', arguments: {} }));
    const noteRefA = extractRef(snapA, /textbox "Session Note"/i);
    const saveRefA = extractRef(snapA, /button "Save Token"/i);
    const noteRefB = extractRef(snapB, /textbox "Session Note"/i);
    const saveRefB = extractRef(snapB, /button "Save Token"/i);
    assert.ok(noteRefA && saveRefA && noteRefB && saveRefB);

    await Promise.all([
      (async () => {
        const tA = await clientA.callTool({ name: 'browser_type', arguments: { target: noteRefA, text: 'scoped-token-a', submit: false } });
        assert.notEqual(tA.isError, true, `typeA failed: ${getTextContent(tA)}`);
        const cA = await clientA.callTool({ name: 'browser_click', arguments: { target: saveRefA } });
        assert.notEqual(cA.isError, true, `clickA failed: ${getTextContent(cA)}`);
      })(),
      (async () => {
        const tB = await clientB.callTool({ name: 'browser_type', arguments: { target: noteRefB, text: 'scoped-token-b', submit: false } });
        assert.notEqual(tB.isError, true, `typeB failed: ${getTextContent(tB)}`);
        const cB = await clientB.callTool({ name: 'browser_click', arguments: { target: saveRefB } });
        assert.notEqual(cB.isError, true, `clickB failed: ${getTextContent(cB)}`);
      })(),
    ]);

    // Verify tabA2 (same URL, same profile, not authorized) was untouched
    assert.equal(await pageA2.locator('#heading').textContent(), 'Shared URL Page');
    assert.equal(await pageA2.locator('#note').inputValue(), '');

    // Close MCP clients & disconnect browser, verify Electron tabs and persistent sessions survive
    await clientA.close();
    await clientB.close();
    clientA = null;
    clientB = null;
    await browser.close();
    browser = null;

    const state = await harness.call('inspectState');
    assert.equal(state.windowDestroyed, false, 'Main Electron window must survive MCP disconnect');
    assert.equal(state.activeTabId, tabA1.tabId, 'Background MCP operations must not steal foreground tab');
    const liveA1 = state.tabs.find((item) => item.tabId === tabA1.tabId);
    const liveB1 = state.tabs.find((item) => item.tabId === tabB1.tabId);
    assert.equal(liveA1?.storageToken, 'scoped-token-a');
    assert.equal(liveB1?.storageToken, 'scoped-token-b');

    await harness.call('quit');
  } finally {
    await clientA?.close().catch(() => {});
    await clientB?.close().catch(() => {});
    if (browser) await browser.close().catch(() => {});
    if (harness && harness.child.exitCode === null) harness.child.kill('SIGKILL');
    server.closeAllConnections?.();
    server.close();
    await rm(profileDir, { recursive: true, force: true, maxRetries: 15, retryDelay: 100 });
  }
});
