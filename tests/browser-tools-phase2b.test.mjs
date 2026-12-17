import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { BrowserTools, browserTools } from '../dist/desktop/browser-tools.js';

const png = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=', 'base64');

function makeCdpEnv(directory) {
  let attached = false;
  let devToolsOpened = false;
  const cdpCalls = [];
  const isoCalls = [];
  const listeners = new Map();
  const extractPrefix = (code) => {
    const m = code.match(/const ref = ("[^"]+") \+ '-' \+ \(i \+ 1\)/);
    return m ? JSON.parse(m[1]) : '1-f0';
  };

  const wc = {
    getURL: () => 'https://app.test/editor',
    isDestroyed: () => false,
    isDevToolsOpened: () => devToolsOpened,
    on: (ev, fn) => {
      if (!listeners.has(ev)) listeners.set(ev, []);
      listeners.get(ev).push(fn);
    },
    capturePage: async () => ({ getSize: () => ({ width: 1, height: 1 }), toPNG: () => png }),
    debugger: {
      isAttached: () => attached,
      attach: () => { attached = true; cdpCalls.push({ op: 'attach' }); },
      detach: () => { attached = false; cdpCalls.push({ op: 'detach' }); },
      sendCommand: async (method, params) => {
        cdpCalls.push({ method, params });
        if (method === 'DOM.getDocument') return { root: { nodeId: 1 } };
        if (method === 'DOM.querySelector') return { nodeId: 42 };
        return {};
      }
    },
    executeJavaScriptInIsolatedWorld: async (_w, scripts) => {
      const code = scripts[0].code;
      isoCalls.push(code);
      if (code.includes('querySelectorAll') && code.includes('SELECTOR')) {
        const prefix = extractPrefix(code);
        return {
          url: 'https://app.test/editor',
          title: 'Editor',
          text: 'ready',
          elements: [
            { ref: `${prefix}-1`, tag: 'button', label: 'Menu', rect: { x: 10, y: 20, w: 80, h: 30 }, inViewport: true },
            { ref: `${prefix}-2`, tag: 'input', type: 'file', label: 'Upload', rect: { x: 10, y: 70, w: 120, h: 30 }, inViewport: true }
          ]
        };
      }
      if (code.includes('r.left + r.width / 2')) {
        return { x: 50, y: 35 };
      }
      return true;
    }
  };

  const tab = { id: 'tab-1', revision: 1, view: { webContents: wc } };
  const tools = new BrowserTools({ get: () => tab }, directory);
  return {
    tools, wc, cdpCalls, isoCalls,
    setDevToolsOpened: (v) => { devToolsOpened = v; },
    emitConsole: (level, message) => {
      for (const fn of listeners.get('console-message') ?? []) fn({}, level, message, 12, 'app.js');
    }
  };
}

test('Phase 2B tool definitions and schema are registered', () => {
  const names = new Set(browserTools.map(t => t.function.name));
  assert.ok(!names.has('browser_hover'), 'browser_hover should be removed from active tool definitions');
  for (const expected of ['browser_mouse', 'browser_drag', 'browser_upload_file']) {
    assert.ok(names.has(expected), `missing ${expected}`);
  }
  const ssProps = browserTools.find(t => t.function.name === 'browser_screenshot').function.parameters.properties;
  assert.ok(ssProps.annotate);
});

test('browser_hover, browser_mouse, and browser_drag dispatch CDP mouse events and respect DevTools lock', async () => {
  const env = makeCdpEnv();
  const read = await env.tools.run('browser_read', {}, { tabId: 'tab-1' }, async () => {});
  const btnRef = read.elements[0].ref;
  env.cdpCalls.length = 0;

  const hover = await env.tools.run('browser_hover', { ref: btnRef }, { tabId: 'tab-1' }, async () => {});
  assert.deepEqual(hover, { hovered: btnRef, x: 50, y: 35 });
  assert.equal(env.cdpCalls[0].op, 'attach');
  assert.equal(env.cdpCalls[1].method, 'Input.dispatchMouseEvent');
  assert.equal(env.cdpCalls[1].params.type, 'mouseMoved');
  assert.equal(env.cdpCalls.at(-1).op, 'detach');

  env.cdpCalls.length = 0;
  await env.tools.run('browser_mouse', { action: 'rightclick', x: 100, y: 200 }, { tabId: 'tab-1' }, async () => {});
  assert.ok(env.cdpCalls.some(c => c.method === 'Input.dispatchMouseEvent' && c.params.button === 'right'));

  env.cdpCalls.length = 0;
  await env.tools.run('browser_drag', { fromX: 10, fromY: 10, toX: 110, toY: 110 }, { tabId: 'tab-1' }, async () => {});
  const moves = env.cdpCalls.filter(c => c.method === 'Input.dispatchMouseEvent' && c.params.type === 'mouseMoved');
  assert.ok(moves.length >= 6);

  env.setDevToolsOpened(true);
  await assert.rejects(
    env.tools.run('browser_mouse', { action: 'click', x: 10, y: 10 }, { tabId: 'tab-1' }, async () => {}),
    /开发者工具/
  );
});

test('browser_press supports modifier combinations via CDP', async () => {
  const env = makeCdpEnv();
  await env.tools.run('browser_press', { key: 'Control+a' }, { tabId: 'tab-1' }, async () => {});
  const down = env.cdpCalls.find(c => c.method === 'Input.dispatchKeyEvent' && c.params.type === 'rawKeyDown');
  assert.ok(down);
  assert.equal(down.params.modifiers, 2);
  assert.equal(down.params.key, 'a');
  assert.equal(down.params.code, 'KeyA');
});

test('browser_upload_file validates paths, authorizes file scope, calls DOM.setFileInputFiles, and cleans up attribute', async (t) => {
  const dir = await mkdtemp(path.join(tmpdir(), 'dv-upload-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const sampleFile = path.join(dir, 'report.txt');
  await writeFile(sampleFile, 'hello');

  const env = makeCdpEnv(dir);
  const read = await env.tools.run('browser_read', {}, { tabId: 'tab-1' }, async () => {});
  const fileRef = read.elements[1].ref;

  const grants = [];
  const res = await env.tools.run('browser_upload_file', { ref: fileRef, paths: [sampleFile] }, { tabId: 'tab-1' }, async (...a) => grants.push(a));
  assert.equal(res.uploaded, 1);
  assert.ok(grants.some(g => g[0] === `file:${sampleFile}`));
  const setFilesCall = env.cdpCalls.find(c => c.method === 'DOM.setFileInputFiles');
  assert.ok(setFilesCall);
  assert.equal(setFilesCall.params.nodeId, 42);
  assert.deepEqual(setFilesCall.params.files, [sampleFile]);
  assert.ok(env.isoCalls.at(-1).includes('removeAttribute'));
});

test('browser_read drains consoleErrors and browser_screenshot annotate injects and removes SoM overlay', async (t) => {
  const dir = await mkdtemp(path.join(tmpdir(), 'dv-som-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const env = makeCdpEnv(dir);

  await env.tools.run('browser_read', {}, { tabId: 'tab-1' }, async () => {});
  env.emitConsole(0, 'ignored debug');
  env.emitConsole(2, 'Uncaught TypeError: x is null');

  const secondRead = await env.tools.run('browser_read', {}, { tabId: 'tab-1' }, async () => {});
  assert.equal(secondRead.consoleErrors.length, 1);
  assert.match(secondRead.consoleErrors[0].message, /Uncaught TypeError/);

  const shot = await env.tools.run('browser_screenshot', { annotate: true }, { tabId: 'tab-1' }, async () => {});
  assert.ok(shot.path);
  assert.ok(env.isoCalls.some(c => c.includes('__dv_som_overlay__') && c.includes('appendChild')));
  assert.ok(env.isoCalls.some(c => c.includes('__dv_som_overlay__') && c.includes('remove()')));
});
