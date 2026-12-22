import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { spawnSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

test('Phase 0: production dependencies pin official @playwright/mcp, @modelcontextprotocol/sdk, and matching playwright without legacy 1.66.1', async () => {
  const pkg = JSON.parse(await readFile(path.resolve('package.json'), 'utf8'));
  assert.equal(pkg.dependencies['@playwright/mcp'], '0.0.88');
  assert.ok(pkg.dependencies['@modelcontextprotocol/sdk'], '@modelcontextprotocol/sdk must be a production dependency');
  assert.equal(pkg.devDependencies['@modelcontextprotocol/sdk'], undefined, '@modelcontextprotocol/sdk should not remain in devDependencies');
  assert.equal(pkg.dependencies['playwright'], '1.67.0-alpha-2026-12-17');
  assert.equal(pkg.dependencies['playwright-core'], undefined);

  const lockRaw = await readFile(path.resolve('package-lock.json'), 'utf8');
  assert.equal(lockRaw.includes('"1.66.1"'), false, 'package-lock.json must not retain legacy playwright-core@1.66.1');
});

test('Phase 0: ProtectedElectronCdpBridge rejects unauthorized clients and isolates tabs without --remote-debugging-port', async () => {
  const tmpDir = await mkdtemp(path.join(os.tmpdir(), 'dv-cdp-bridge-test-'));
  const scriptPath = path.join(tmpDir, 'verify-bridge.cjs');
  const script = `
const assert = require('node:assert/strict');
const http = require('node:http');
const { existsSync } = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');
const { app, BrowserWindow, WebContentsView } = require('electron');

const repoRequire = createRequire(${JSON.stringify(path.resolve('package.json'))});
const { chromium } = repoRequire('playwright');

const userDataDir = ${JSON.stringify(path.join(tmpDir, 'userdata'))};
app.setPath('userData', userDataDir);
app.setPath('sessionData', userDataDir);
app.disableHardwareAcceleration();

app.whenReady().then(async () => {
  try {
    const { ProtectedElectronCdpBridge } = await import(${JSON.stringify('file:///' + path.resolve('dist/desktop/electron-cdp-bridge.js').replace(/\\\\/g, '/'))});
    const { BrowserMcpHost } = await import(${JSON.stringify('file:///' + path.resolve('dist/desktop/browser-mcp-host.js').replace(/\\\\/g, '/'))});

    // 1. Ensure Electron is NOT exposing DevToolsActivePort / --remote-debugging-port
    assert.equal(app.commandLine.hasSwitch('remote-debugging-port'), false);
    assert.equal(existsSync(path.join(userDataDir, 'DevToolsActivePort')), false);

    const shellWin = new BrowserWindow({ show: false, width: 800, height: 600 });
    await shellWin.loadURL('data:text/html,<title>DV-AGENT Shell Secret</title><h1>Shell</h1>');

    const tabA = new WebContentsView({ webPreferences: { partition: 'persist:profile-a' } });
    const tabB = new WebContentsView({ webPreferences: { partition: 'persist:profile-b' } });
    shellWin.contentView.addChildView(tabA);
    shellWin.contentView.addChildView(tabB);
    await tabA.webContents.loadURL('data:text/html,<title>Profile A Tab</title><p>Alpha</p>');
    await tabB.webContents.loadURL('data:text/html,<title>Profile B Secret</title><p>Beta</p>');

    const bridge = new ProtectedElectronCdpBridge();
    const attached = await bridge.attachTab('tab-a', tabA.webContents, 'profile-a');
    assert.equal(bridge.getBoundProfile('tab-a'), 'profile-a');

    // Credential redaction must strip both path token and Bearer header from error messages
    const rawErr = \`connectOverCDP failed at \${attached.endpoint} with \${attached.headers.Authorization}\`;
    const sanitized = bridge.sanitizeError(new Error(rawErr));
    assert.equal(sanitized.includes(attached.endpoint.split('/cdp/')[1]), false);
    assert.ok(sanitized.includes('/cdp/[REDACTED]'));
    assert.ok(sanitized.includes('Bearer [REDACTED]'));

    // 2. HTTP GET to bridge port must return 403
    const httpStatus = await new Promise((resolve, reject) => {
      const req = http.get({ host: '127.0.0.1', port: bridge.port, path: '/json/list' }, (res) => {
        res.resume();
        resolve(res.statusCode);
      });
      req.on('error', reject);
    });
    assert.equal(httpStatus, 403);

    // 3. Unauthorized WebSocket / CDP client must be rejected
    await assert.rejects(
      chromium.connectOverCDP(\`ws://127.0.0.1:\${bridge.port}/cdp/invalid-token\`),
      /403|Unexpected server response|WebSocket|connectOverCDP/i,
    );
    await assert.rejects(
      chromium.connectOverCDP(attached.endpoint), // missing Authorization header
      /403|Unexpected server response|WebSocket|connectOverCDP/i,
    );

    // 4. Authorized BrowserMcpHost ONLY sees tab-a (never shellWin or tabB)
    const tabsStub = {
      get(id) {
        if (id === 'tab-a') return { id: 'tab-a', revision: 1, view: tabA };
        throw new Error('not found');
      },
      async getCdpTargetId() { return attached.targetId; },
    };
    const host = new BrowserMcpHost({
      tabs: tabsStub,
      cdpBridge: bridge,
      outputDir: path.join(userDataDir, 'mcp-out'),
    });

    const snap = await host.call(
      { runId: 'run-a', profileId: 'profile-a', tabId: 'tab-a', pageRevision: 1 },
      'browser_snapshot',
      {},
      new AbortController().signal,
    );
    const snapText = snap.content.filter((c) => c.type === 'text').map((c) => c.text).join('\\n');
    assert.ok(snapText.includes('Alpha'));
    assert.equal(snapText.includes('Beta'), false);
    assert.equal(snapText.includes('Shell'), false);

    const tabsList = await host.call(
      { runId: 'run-a', profileId: 'profile-a', tabId: 'tab-a', pageRevision: 1 },
      'browser_tabs',
      { action: 'list' },
      new AbortController().signal,
    );
    const tabsText = tabsList.content.filter((c) => c.type === 'text').map((c) => c.text).join('\\n');
    assert.ok(tabsText.includes('Profile A Tab'));
    assert.equal(tabsText.includes('Profile B Secret'), false);
    assert.equal(tabsText.includes('DV-AGENT Shell Secret'), false);

    await host.dispose();
    await bridge.dispose();
    app.exit(0);
  } catch (err) {
    console.error(err);
    app.exit(1);
  }
});
`;
  await writeFile(scriptPath, script, 'utf8');
  try {
    const electronBin = path.resolve(
      process.platform === 'win32'
        ? 'node_modules/electron/dist/electron.exe'
        : 'node_modules/.bin/electron',
    );
    assert.ok(existsSync(electronBin), 'Electron binary must exist');
    const env = { ...process.env, ELECTRON_ENABLE_LOGGING: '1' };
    delete env.ELECTRON_RUN_AS_NODE;
    const res = spawnSync(electronBin, [scriptPath], { env, encoding: 'utf8', timeout: 45_000 });
    assert.equal(res.status, 0, `Electron bridge test failed:\nSTDOUT:\n${res.stdout}\nSTDERR:\n${res.stderr}`);
  } finally {
    await rm(tmpDir, { recursive: true, force: true }).catch(() => {});
  }
});
