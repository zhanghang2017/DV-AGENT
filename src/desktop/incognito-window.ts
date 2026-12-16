import {HistoryConfirmation} from './history-confirmation.js';
import { BrowserWindow, Menu, WebContentsView, clipboard, session, type WebContents } from 'electron';
import { randomUUID } from 'node:crypto';
import path from 'node:path';
import type { Repository } from './repository.js';
import { Tabs, address, buildOmniboxDirectSuggestion, isInternalUrl, clampSideWidth, SASH_WIDTH, MIN_SIDE_WIDTH, MAX_SIDE_WIDTH, MIN_WORKSPACE_WIDTH } from './tabs.js';
import type { CertificatePolicy } from './certificate-policy.js';
import { rankOmniboxSuggestions } from './omnibox-ranker.js';
import { TabStore } from './tab-store.js';
import { searchURL, currentSearchEngine } from './search-url.js';

export interface IncognitoWindowDeps {
  repository: Repository;
  uiRoot: string;
  preloadPath: string;
  onNewIncognito: () => void;
  registerHandler: (wc: WebContents, handler: (method: string, args: any, frame: Electron.WebFrameMain|null) => Promise<any>) => void;
  unregisterHandler: (wc: WebContents) => void;
  certificatePolicy?: CertificatePolicy;
}

export async function createIncognitoWindow(deps: IncognitoWindowDeps): Promise<BrowserWindow> {
  const partition = `incognito-${randomUUID()}`;
  const sess = session.fromPartition(partition);
  sess.setPermissionRequestHandler((_wc, _perm, callback) => callback(false));

  const win = new BrowserWindow({
    width: 1360,
    height: 900,
    minWidth: 980,
    minHeight: 640,
    show: process.env.DV_AGENT_SMOKE !== '1',
    frame: false,
    backgroundColor: '#202124',
    webPreferences: {
      preload: deps.preloadPath,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  const createOverlay = () => {
    const view = new WebContentsView({
      webPreferences: {
        preload: deps.preloadPath,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    view.setBackgroundColor('#00000000');
    view.setVisible(false);
    win.contentView.addChildView(view);
    return view;
  };

  const omniboxView = createOverlay();
  const findView = createOverlay();
  const browserMenuView = createOverlay();
  const contextMenuView = createOverlay();
  const historyConfirmation=new HistoryConfirmation(win,deps.preloadPath,path.join(deps.uiRoot,'history-confirmation.html'));

  let omniboxOpen = false;
  let omniboxHold = false;
  let findOverlayOpen = false;
  let browserMenuOpen = false;
  let browserMenuAnchorRight = 0;
  let contextMenuOpen = false;
  let contextMenuState: { tabId: string; x: number; y: number; linkHref: string; srcURL: string; selected: string } | null = null;
  let omniboxBounds = { x: 120, y: 84, width: 520, height: 320 };

  const chats = new Map<string, any>();
  let activeChatId = '';

  const emit = (event: any = { type: 'state' }) => {
    if (!win.isDestroyed()) win.webContents.send('app:event', event);
  };

  const emitWindow = () => emit({ type: 'window-state', maximized: win.isMaximized() });
  win.on('maximize', emitWindow);
  win.on('unmaximize', emitWindow);
  win.on('restore', emitWindow);

  const tabStore = new TabStore(deps.repository);
  tabStore.incognito = true;

  const positionFind = () => {
    if (win.isDestroyed()) return;
    const [w] = win.getContentSize();
    const sideW = tabs?.side ? tabs.effectiveSideWidth(w) + SASH_WIDTH : 0;
    const width = 360;
    findView.setBounds({ x: Math.max(8, w - sideW - width - 16), y: 94, width, height: 58 });
  };
  const setFindOverlayOpen = (open: boolean) => {
    if(open&&historyConfirmation.open)return;
    findOverlayOpen = !!open;
    tabs?.setFindOpen(findOverlayOpen);
    if (findOverlayOpen) {
      setOmniboxOpen(false);
      setBrowserMenuOpen(false);
      win.contentView.addChildView(findView);
      positionFind();
      findView.setVisible(true);
      findView.webContents.focus();
      findView.webContents.send('app:event', { type: 'find-focus' });
    } else {
      findView.setVisible(false);
    }
  };
  const setOmniboxOpen = (open: boolean) => {
    if(open&&historyConfirmation.open)return;
    omniboxOpen = !!open;
    if (omniboxOpen) {
      win.contentView.addChildView(omniboxView);
      omniboxView.setBounds(omniboxBounds);
      omniboxView.setVisible(true);
    } else {
      omniboxHold = false;
      omniboxView.setVisible(false);
    }
  };
  const positionBrowserMenu = () => {
    if (win.isDestroyed()) return;
    const [w, h] = win.getContentSize();
    const top = 88;
    const shadow = { inline: 20, top: 16, bottom: 24 };
    const width = Math.min(260, w - shadow.inline * 2);
    const height = Math.min(410, h - top - shadow.bottom);
    const rightInset = Math.max(shadow.inline, browserMenuAnchorRight ? (w - Math.round(browserMenuAnchorRight) + 4) : 18);
    const left = Math.max(shadow.inline, w - width - rightInset);
    browserMenuView.setBounds({
      x: left - shadow.inline,
      y: top - shadow.top,
      width: width + shadow.inline * 2,
      height: height + shadow.top + shadow.bottom,
    });
  };
  const setBrowserMenuOpen = (open: boolean, anchorRight?: number) => {
    if(open&&historyConfirmation.open)return;
    if (typeof anchorRight === 'number' && Number.isFinite(anchorRight)) browserMenuAnchorRight = anchorRight;
    browserMenuOpen = !!open;
    if (browserMenuOpen) {
      win.contentView.addChildView(browserMenuView);
      positionBrowserMenu();
      browserMenuView.setVisible(true);
      browserMenuView.webContents.focus();
    } else {
      browserMenuView.setVisible(false);
    }
  };
  const setContextMenuOpen = (open: boolean, bounds?: { x: number; y: number; width: number; height: number }) => {
    if(open&&historyConfirmation.open)return;
    contextMenuOpen = !!open;
    if (contextMenuOpen && bounds) {
      win.contentView.addChildView(contextMenuView);
      contextMenuView.setBounds(bounds);
      contextMenuView.setVisible(true);
      contextMenuView.webContents.focus();
    } else {
      contextMenuView.setVisible(false);
      contextMenuState = null;
    }
  };

  const tabs: Tabs = new Tabs(
    win,
    tabStore,
    () => {
      tabs.layout();
      historyConfirmation.keepFocus();
      if (findOverlayOpen) positionFind();
      emit();
    },
    () => {},
    () => {},
    () => {
      if (omniboxOpen) win.contentView.addChildView(omniboxView);
      if (findOverlayOpen) win.contentView.addChildView(findView);
      if (browserMenuOpen) win.contentView.addChildView(browserMenuView);
      if (contextMenuOpen) win.contentView.addChildView(contextMenuView);
      historyConfirmation.raise();
    },
    () => {
      if (omniboxOpen) setOmniboxOpen(false);
      if (browserMenuOpen) setBrowserMenuOpen(false);
      if (contextMenuOpen) setContextMenuOpen(false);
    },
    () => {},
    (event) => {
      if (event.type === 'find-open') setFindOverlayOpen(true);
      else if (event.type === 'find-result' && !findView.webContents.isDestroyed()) findView.webContents.send('app:event', event);
    },
    (tabId, params) => {
      if(historyConfirmation.open)return;
      setOmniboxOpen(false);
      setBrowserMenuOpen(false);
      const selected = String(params.selectionText ?? '').trim();
      const linkHref = params.linkURL && /^https?:/.test(params.linkURL) ? params.linkURL : '';
      const srcURL = params.srcURL && /^https?:/.test(params.srcURL) ? params.srcURL : '';
      contextMenuState = { tabId, x: params.x, y: params.y, linkHref, srcURL, selected };
      const tab = tabs.items.find((t) => t.id === tabId);
      const wc = tab?.view.webContents;
      const items: { id: string; label: string }[] = [];
      if (linkHref) { items.push({ id: 'open-link-tab', label: '在新标签页中打开链接' }, { id: 'copy-link', label: '复制链接地址' }); }
      if (params.mediaType === 'image' && srcURL) { items.push({ id: 'copy-image', label: '复制图片' }, { id: 'copy-image-url', label: '复制图片地址' }); }
      if (selected) { items.push({ id: 'copy', label: '复制' }, { id: 'search-selection', label: `搜索 “${selected.slice(0, 18)}”` }); }
      else if (params.isEditable) { items.push({ id: 'paste', label: '粘贴' }); }
      if (!linkHref && !selected && !params.isEditable && params.mediaType !== 'image') {
        items.push({ id: 'back', label: '后退' }, { id: 'forward', label: '前进' }, { id: 'reload', label: '重新加载' });
      }
      items.push({ id: 'inspect', label: '检查' });
      const [winW, winH] = win.getContentSize();
      const width = 220;
      const height = Math.min(340, items.length * 32 + 12);
      const tabBounds = tab?.view.getBounds() ?? { x: 0, y: 84, width: winW, height: winH - 84 };
      const x = Math.max(8, Math.min(winW - width - 8, tabBounds.x + params.x));
      const y = Math.max(84, Math.min(winH - height - 8, tabBounds.y + params.y));
      if (!contextMenuView.webContents.isDestroyed()) {
        contextMenuView.webContents.send('app:event', {
          type: 'context-menu-data',
          items,
          canBack: !!wc?.navigationHistory.canGoBack(),
          canForward: !!wc?.navigationHistory.canGoForward(),
        });
      }
      setContextMenuOpen(true, { x, y, width, height });
    },
    () => partition,
    () => {},
    deps.onNewIncognito,
    deps.certificatePolicy,
  );
  tabs.selectionChanged = () => {
    if (findOverlayOpen) setFindOverlayOpen(false);
    if (contextMenuOpen) setContextMenuOpen(false);
    emit();
  };

  const getId = (v: any) => {
    if (typeof v !== 'string' || v.length > 100) throw new Error('无效 ID');
    return v;
  };

  const handleInvoke = async (method: string, args: any = {}) => {
    switch (method) {
      case 'state': {
        const activeTab = tabs.items.find((t) => t.id === tabs.active);
        const settingsOpen = !!activeTab && isInternalUrl(activeTab.url);
        return {
          settings: deps.repository.publicSettings(),
          builtinSkills: [],
          skillMigrationIssues: {},
          mcp: [],
          running: null,
          activeChat: activeChatId,
          window: { maximized: win.isMaximized() },
          tabs: tabs.state(),
          active: tabs.active,
          activeTabChatId: activeTab?.chatId ?? '',
          side: tabs.side,
          sideWidth: tabs.sideWidth,
          settingsOpen,
          findOpen: tabs.findOpen,
          bookmarked: false,
          runs: [],
          builtinTools: [],
          aiFloating: false,
          aiFloatPinned: false,
          downloads: [],
          downloadsOpen: false,
          permission: null,
          pendingPermissions: [],
          profile: null,
          profiles: [],
          incognito: true,
          needsProfileOnboarding: false,
          browserPrefs: currentSearchEngine(),
          backend: { status: 'offline', message: '无痕浏览窗口（本地数据不落盘）' },
        };
      }
      case 'window.newIncognito': deps.onNewIncognito(); return true;
      case 'window':
        if (args.action === 'minimize') win.minimize();
        else if (args.action === 'maximize') { if (win.isMaximized()) win.unmaximize(); else win.maximize(); }
        else if (args.action === 'close') win.close();
        return;
      case 'tab.new': return tabs.create(typeof args?.url === 'string' && args.url ? address(args.url) : '');
      case 'tab.select': return tabs.select(getId(args.id));
      case 'tab.close': return tabs.close(getId(args.id));
      case 'tab.menu': {
        const id = getId(args.id), tab = tabs.get(id), index = tabs.items.indexOf(tab);
        Menu.buildFromTemplate([
          { label: '在右侧新建标签页', click: () => tabs.create('', { afterId: id }) },
          { label: '复制标签页', click: () => tabs.create(tab.url || '', { afterId: id }) },
          { label: '重新加载', enabled: !!tab.url && !isInternalUrl(tab.url), click: () => { void tabs.reload(id); } },
          { type: 'separator' },
          { label: '关闭标签页', click: () => tabs.close(id) },
          { label: '关闭其他标签页', enabled: tabs.items.length > 1, click: () => tabs.closeOthers(id) },
          { label: '关闭右侧标签页', enabled: index >= 0 && index < tabs.items.length - 1, click: () => tabs.closeRight(id) },
        ]).popup({ window: win });
        return;
      }
      case 'navigate': setOmniboxOpen(false); if (typeof args.url !== 'string') throw new Error('无效网址'); return tabs.navigate(tabs.active, args.url);
      case 'navigation': return tabs.action(String(args.action));
      case 'cert.proceed': return tabs.proceedUnsafe(typeof args.tabId === 'string' && args.tabId ? args.tabId : undefined);
      case 'cert.back': tabs.backToSafety(typeof args.tabId === 'string' && args.tabId ? args.tabId : undefined); return true;
      case 'find.open': setFindOverlayOpen(!!args.open); return findOverlayOpen;
      case 'find.query': return tabs.find(String(args.text ?? ''), args.forward !== false, !!args.findNext);
      case 'tab.zoom': {
        const mode = args.mode === 'in' || args.mode === 'out' ? args.mode : 'reset';
        const factor = tabs.zoom(mode);
        if (browserMenuOpen && !browserMenuView.webContents.isDestroyed()) {
          browserMenuView.webContents.send('app:event', { type: 'menu-data', zoom: Math.round(factor * 100), hasPage: true });
        }
        return factor;
      }
      case 'devtools.toggle': setBrowserMenuOpen(false); tabs.toggleDevTools(); return;
      case 'browser.menu': {
        if (!args.open) { setBrowserMenuOpen(false); return false; }
        setOmniboxOpen(false);
        const active = tabs.items.find((t) => t.id === tabs.active);
        const hasPage = !!active?.url && !isInternalUrl(active.url);
        const zoom = hasPage && !active.view.webContents.isDestroyed() ? Math.round((active.view.webContents.getZoomFactor?.() ?? 1) * 100) : 100;
        if (!browserMenuView.webContents.isDestroyed()) browserMenuView.webContents.send('app:event', { type: 'menu-data', zoom, hasPage });
        setBrowserMenuOpen(true, args.anchorRight);
        return true;
      }
      case 'omnibox.hold': omniboxHold = !!args.hold; return omniboxHold;
      case 'omnibox.open': {
        if (!args.open) { if (!omniboxHold) setOmniboxOpen(false); return; }
        const query = typeof args.query === 'string' ? args.query : '';
        if (Number.isFinite(args.x) && Number.isFinite(args.y) && Number.isFinite(args.width)) {
          omniboxBounds = { x: Number(args.x) - 20, y: Number(args.y) - 6, width: Number(args.width) + 40, height: Number(args.height) || 320 };
        }
        const direct = buildOmniboxDirectSuggestion(query);
        const items = rankOmniboxSuggestions({ query, direct, openTabs: tabs.state(), maxItems: 8 });
        if (!items.length) { setOmniboxOpen(false); return; }
        omniboxBounds.height = Math.min(380, items.length * 40 + 44);
        if (!omniboxView.webContents.isDestroyed()) omniboxView.webContents.send('app:event', { type: 'omnibox-data', query, items });
        setOmniboxOpen(true);
        return;
      }
      case 'omnibox.nav': if (omniboxOpen && !omniboxView.webContents.isDestroyed()) omniboxView.webContents.send('app:event', { type: 'omnibox-nav', key: String(args.key ?? '') }); return;
      case 'omnibox.preview': if (typeof args.url === 'string' && !win.isDestroyed()) win.webContents.send('app:event', { type: 'omnibox-preview', url: args.url }); return;
      case 'omnibox.close': setOmniboxOpen(false); return;
      case 'omnibox.pick': {
        setOmniboxOpen(false);
        if (typeof args.tabId === 'string' && tabs.items.some((t) => t.id === args.tabId)) tabs.select(args.tabId);
        else if (typeof args.url === 'string') await tabs.navigate(tabs.active, args.url);
        return;
      }
      case 'context.close': setContextMenuOpen(false); return true;
      case 'context.action': {
        const ctx = contextMenuState;
        const actionId = typeof args.id === 'string' ? args.id : '';
        setContextMenuOpen(false);
        if (!ctx || !actionId) return false;
        const tab = tabs.items.find((t) => t.id === ctx.tabId);
        if (!tab || tab.view.webContents.isDestroyed()) return false;
        const wc = tab.view.webContents;
        if (actionId === 'open-link-tab' && ctx.linkHref) { tabs.create(ctx.linkHref, { afterId: ctx.tabId }); return true; }
        if (actionId === 'copy-link' && ctx.linkHref) { clipboard.writeText(ctx.linkHref); return true; }
        if (actionId === 'copy-image') { wc.copyImageAt(ctx.x, ctx.y); return true; }
        if (actionId === 'copy-image-url' && ctx.srcURL) { clipboard.writeText(ctx.srcURL); return true; }
        if (actionId === 'copy') { wc.copy(); return true; }
        if (actionId === 'paste') { wc.paste(); return true; }
        if (actionId === 'search-selection' && ctx.selected) { tabs.create(searchURL(ctx.selected), { afterId: ctx.tabId }); return true; }
        if (actionId === 'back' && wc.navigationHistory.canGoBack()) { wc.navigationHistory.goBack(); return true; }
        if (actionId === 'forward' && wc.navigationHistory.canGoForward()) { wc.navigationHistory.goForward(); return true; }
        if (actionId === 'reload' && tab.url) { void tabs.reload(ctx.tabId); return true; }
        if (actionId === 'inspect') { wc.inspectElement(ctx.x, ctx.y); return true; }
        return false;
      }
      case 'side': tabs.side = !!args.open; tabs.layout(); emit(); return tabs.side;
      case 'side.resize': {
        const [contentWidth] = win.getContentSize();
        const maxWidth = Math.max(MIN_SIDE_WIDTH, Math.min(MAX_SIDE_WIDTH, contentWidth - MIN_WORKSPACE_WIDTH - SASH_WIDTH));
        tabs.sideWidth = clampSideWidth(Number(args.width), contentWidth);
        if (tabs.sideWidth > maxWidth) tabs.sideWidth = maxWidth;
        tabs.layout();
        return tabs.sideWidth;
      }
      case 'settings': {
        setBrowserMenuOpen(false);
        const sec = typeof args.section === 'string' ? args.section : 'browser';
        const target = sec === 'history' ? 'dv://history' : sec === 'bookmarks' ? 'dv://bookmarks' : `dv://settings/${sec}`;
        tabs.openInternal(target);
        return true;
      }
      case 'history.list': case 'searchHistory.list': return { items: [] };
      case 'history.remove': case 'history.clear': case 'searchHistory.remove': case 'searchHistory.clear': return true;
      case 'bookmark.list': return { folders: [], items: [] };
      case 'login.list': return { items: [], neverList: [] };
      case 'chat.list': return { items: [...chats.values()], nextCursor: null };
      case 'chat.new': {
        const id = randomUUID();
        chats.set(id, { id, title: '无痕对话', modelId: '', messages: [], traces: [], updated: Date.now() });
        activeChatId = id;
        emit();
        return id;
      }
      case 'chat.get': return chats.get(args.id) ?? null;
      case 'chat.select': activeChatId = String(args.id ?? ''); emit(); return true;
      case 'chat.remove':
      case 'chat.removeMany': {
        const ids=method==='chat.remove'?[args.id]:args.all===true?[...chats.keys()]:Array.isArray(args.ids)?args.ids:[];
        const deleted=new Set<string>();
        for(const id of ids)if(typeof id==='string'&&chats.delete(id))deleted.add(id);
        if(deleted.has(activeChatId))activeChatId=[...chats.keys()][0]??'';
        for(const tab of tabs.items)if(tab.chatId&&deleted.has(tab.chatId))tab.chatId='';
        emit();
        return method==='chat.remove'?true:deleted.size;
      }
      default: return null;
    }
  };

  const ownedWebContents = [
    win.webContents,
    omniboxView.webContents,
    findView.webContents,
    browserMenuView.webContents,
    contextMenuView.webContents,
  ];
  for (const wc of ownedWebContents) deps.registerHandler(wc, async (method,args)=>{
    if((method==='chat.remove'||method==='chat.removeMany')&&wc!==win.webContents)throw new Error('Untrusted caller');
    if(method==='history.confirm.delete'){
      if(wc!==win.webContents)return false;
      setOmniboxOpen(false);setFindOverlayOpen(false);setBrowserMenuOpen(false);setContextMenuOpen(false);
      return historyConfirmation.ask(args);
    }
    return handleInvoke(method,args);
  });
  const confirmationContents=historyConfirmation.view.webContents;
  deps.registerHandler(confirmationContents,async(method,args,frame)=>
    historyConfirmation.handleInvoke(confirmationContents,frame,method,args));

  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  win.webContents.on('will-navigate', (e) => e.preventDefault());
  win.webContents.on('before-input-event', (e, input) => { if (historyConfirmation.open || tabs.shortcut(input)) e.preventDefault(); });
  win.on('resize', () => {
    tabs.layout();
    if (findOverlayOpen) positionFind();
    if (browserMenuOpen) positionBrowserMenu();
    if (contextMenuOpen) setContextMenuOpen(false);
  });
  win.on('blur', () => {
    if (omniboxOpen) setOmniboxOpen(false);
    if (contextMenuOpen) setContextMenuOpen(false);
  });
  win.on('closed', () => {
    deps.unregisterHandler(confirmationContents);
    for (const wc of ownedWebContents) deps.unregisterHandler(wc);
    chats.clear();
    tabs.destroy();
    for (const v of [omniboxView, findView, browserMenuView, contextMenuView]) {
      if (!v.webContents.isDestroyed()) v.webContents.close();
    }
    void sess.clearStorageData().catch(() => {});
    void sess.clearCache().catch(() => {});
  });

  tabs.create();
  await win.loadFile(path.join(deps.uiRoot, 'index.html'), { query: { incognito: '1' } });
  await omniboxView.webContents.loadFile(path.join(deps.uiRoot, 'omnibox.html'));
  await findView.webContents.loadFile(path.join(deps.uiRoot, 'find.html'));
  await browserMenuView.webContents.loadFile(path.join(deps.uiRoot, 'browser-menu.html'));
  await contextMenuView.webContents.loadFile(path.join(deps.uiRoot, 'context-menu.html'));
  for (const wc of ownedWebContents) {
    void wc.setVisualZoomLevelLimits(1, 1).catch(() => {});
  }
  return win;
}
