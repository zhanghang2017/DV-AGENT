'use strict';

const { app, BrowserWindow, WebContentsView } = require('electron');
const { randomUUID } = require('node:crypto');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

if (!process.env.DV_AGENT_DATA_DIR) {
  throw new Error('DV_AGENT_DATA_DIR is required for playwright-electron-harness');
}

app.setPath('userData', process.env.DV_AGENT_DATA_DIR);
app.setPath('sessionData', process.env.DV_AGENT_DATA_DIR);
app.disableHardwareAcceleration();
app.commandLine.appendSwitch('site-per-process');
app.commandLine.appendSwitch('remote-debugging-address', '127.0.0.1');
app.commandLine.appendSwitch('remote-debugging-port', process.env.DV_AGENT_TEST_CDP_PORT || '0');

let win;
let resolveWebContentsTargetId;
const tabs = new Map();
let activeTabId = '';
const popups = [];

function layout() {
  if (!win || win.isDestroyed()) return;
  const [w, h] = win.getContentSize();
  for (const [id, entry] of tabs.entries()) {
    if (entry.view.webContents.isDestroyed()) continue;
    entry.view.setBounds({ x: 0, y: 0, width: Math.max(800, w), height: Math.max(600, h) });
    entry.view.setVisible(!entry.hidden && id === activeTabId);
  }
}

async function createTab({ url = 'about:blank', partition = 'persist:profile-a', hidden = false, activate = true } = {}) {
  const id = randomUUID();
  const view = new WebContentsView({
    webPreferences: {
      partition,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });
  const entry = { id, view, partition, hidden: Boolean(hidden), targetId: '' };
  tabs.set(id, entry);
  win.contentView.addChildView(view);
  if (!entry.hidden && activate) {
    activeTabId = id;
  }
  layout();

  view.webContents.setWindowOpenHandler(({ url: popupUrl }) => {
    setImmediate(async () => {
      try {
        const created = await createTab({ url: popupUrl, partition, hidden: false, activate: false });
        popups.push(created);
      } catch {
        // ignore popup creation errors during teardown
      }
    });
    return { action: 'deny' };
  });

  if (url && url !== 'about:blank') {
    await view.webContents.loadURL(url);
  }
  entry.targetId = await resolveWebContentsTargetId(view.webContents);
  return {
    tabId: id,
    targetId: entry.targetId,
    webContentsId: view.webContents.id,
    partition,
    hidden: entry.hidden,
    activeTabId,
  };
}

function sendResponse(id, ok, payload) {
  process.send?.({ id, ok, ...(ok ? { result: payload } : { error: String(payload) }) });
}

async function handleCommand(msg) {
  const { cmd, params = {} } = msg;
  if (cmd === 'createTab') {
    return await createTab(params);
  }
  if (cmd === 'getTargetId') {
    const entry = tabs.get(params.tabId);
    if (!entry) throw new Error(`Tab not found: ${params.tabId}`);
    const targetId = await resolveWebContentsTargetId(entry.view.webContents);
    entry.targetId = targetId;
    return { tabId: entry.id, targetId };
  }
  if (cmd === 'selectTab') {
    const entry = tabs.get(params.tabId);
    if (!entry) throw new Error(`Tab not found: ${params.tabId}`);
    entry.hidden = false;
    activeTabId = entry.id;
    layout();
    return { activeTabId };
  }
  if (cmd === 'closeTab') {
    const entry = tabs.get(params.tabId);
    if (!entry) throw new Error(`Tab not found: ${params.tabId}`);
    tabs.delete(params.tabId);
    win.contentView.removeChildView(entry.view);
    entry.view.webContents.close();
    if (activeTabId === params.tabId) {
      const next = [...tabs.values()].find((item) => !item.hidden);
      activeTabId = next ? next.id : '';
    }
    layout();
    return { closed: params.tabId, activeTabId };
  }
  if (cmd === 'getPopups') {
    return { popups: [...popups] };
  }
  if (cmd === 'inspectState') {
    const shellTargetId = await resolveWebContentsTargetId(win.webContents);
    const list = [];
    for (const entry of tabs.values()) {
      const wc = entry.view.webContents;
      const destroyed = wc.isDestroyed();
      let storageToken = null;
      let targetId = entry.targetId;
      if (!destroyed) {
        try {
          targetId = await resolveWebContentsTargetId(wc);
        } catch {
          // keep cached
        }
        try {
          storageToken = await wc.executeJavaScript('window.localStorage.getItem("session_token")', true);
        } catch {
          storageToken = null;
        }
      }
      list.push({
        tabId: entry.id,
        partition: entry.partition,
        hidden: entry.hidden,
        destroyed,
        url: destroyed ? '' : wc.getURL(),
        title: destroyed ? '' : wc.getTitle(),
        targetId,
        storageToken,
      });
    }
    return {
      windowDestroyed: win.isDestroyed(),
      shellTargetId,
      activeTabId,
      tabs: list,
    };
  }
  if (cmd === 'quit') {
    setImmediate(() => app.exit(0));
    return { quitting: true };
  }
  throw new Error(`Unknown command: ${cmd}`);
}

app.whenReady().then(async () => {
  const tabsMod = await import(pathToFileURL(path.resolve('dist/desktop/tabs.js')).href);
  resolveWebContentsTargetId = tabsMod.resolveWebContentsTargetId;

  win = new BrowserWindow({
    width: 1024,
    height: 768,
    show: false,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });
  win.showInactive();
  await win.loadURL('data:text/html,' + encodeURIComponent('<title>DV-AGENT Shell</title><main id="shell-root">Shell</main>'));
  const shellTargetId = await resolveWebContentsTargetId(win.webContents);

  process.send?.({ ready: true, shellTargetId, versions: process.versions });

  process.on('message', async (msg) => {
    if (!msg || typeof msg !== 'object') return;
    try {
      const result = await handleCommand(msg);
      sendResponse(msg.id, true, result);
    } catch (err) {
      sendResponse(msg.id, false, err?.message || err);
    }
  });
});
