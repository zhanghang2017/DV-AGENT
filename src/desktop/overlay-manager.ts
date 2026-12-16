import { BrowserWindow, WebContentsView } from 'electron';
import path from 'node:path';
import type { HistoryConfirmation } from './history-confirmation.js';
import { rankOmniboxSuggestions } from './omnibox-ranker.js';
import type { Repository } from './repository.js';
import { address, buildOmniboxDirectSuggestion, clampSideWidth, MAX_SIDE_WIDTH, MIN_SIDE_WIDTH, MIN_WORKSPACE_WIDTH, SASH_WIDTH, type Tabs } from './tabs.js';

export interface ContextMenuState {
  tabId: string;
  x: number;
  y: number;
  linkHref: string;
  srcURL: string;
  selected: string;
}

export interface OverlayManagerDeps {
  win: BrowserWindow;
  preloadPath: string;
  uiDir: string;
  historyConfirmation: HistoryConfirmation;
  getTabs: () => Tabs;
  getCurrentProfile: () => any;
  repository: Repository;
  emit: (event?: any) => void;
}

export class OverlayManager {
  readonly downloadsView: WebContentsView;
  readonly omniboxView: WebContentsView;
  readonly findView: WebContentsView;
  readonly bookmarkView: WebContentsView;
  readonly browserMenuView: WebContentsView;
  readonly contextMenuView: WebContentsView;
  readonly imagePreviewView: WebContentsView;
  readonly dragShieldView: WebContentsView;
  readonly passwordPromptView: WebContentsView;

  downloadsOpen = false;
  downloadsAnchorRight = 0;
  downloadsHeight = 140;
  imagePreviewOpen = false;
  omniboxOpen = false;
  omniboxHold = false;
  lastOmniboxQuery = '';
  sideDragActive = false;
  findOverlayOpen = false;
  bookmarkOpen = false;
  bookmarkAnchorRight = 0;
  browserMenuOpen = false;
  browserMenuRightInset = 18;
  passwordPromptOpen = false;
  contextMenuOpen = false;
  contextMenuState: ContextMenuState | null = null;
  omniboxBounds = { x: 120, y: 84, width: 520, height: 320 };

  constructor(private deps: OverlayManagerDeps) {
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
      deps.win.contentView.addChildView(view);
      return view;
    };
    this.downloadsView = createOverlay();
    this.omniboxView = createOverlay();
    this.findView = createOverlay();
    this.bookmarkView = createOverlay();
    this.browserMenuView = createOverlay();
    this.contextMenuView = createOverlay();
    this.imagePreviewView = createOverlay();
    this.dragShieldView = createOverlay();
    this.passwordPromptView = createOverlay();
  }

  allViews(): WebContentsView[] {
    return [
      this.downloadsView,
      this.omniboxView,
      this.findView,
      this.bookmarkView,
      this.passwordPromptView,
      this.browserMenuView,
      this.contextMenuView,
      this.imagePreviewView,
      this.dragShieldView,
    ];
  }

  devOverlays(): WebContentsView[] {
    return [
      this.downloadsView,
      this.omniboxView,
      this.findView,
      this.bookmarkView,
      this.browserMenuView,
      this.contextMenuView,
      this.imagePreviewView,
    ];
  }

  async loadAll(): Promise<void> {
    const uiDir = this.deps.uiDir;
    await this.downloadsView.webContents.loadFile(path.join(uiDir, 'downloads.html'));
    await this.omniboxView.webContents.loadFile(path.join(uiDir, 'omnibox.html'));
    await this.findView.webContents.loadFile(path.join(uiDir, 'find.html'));
    await this.bookmarkView.webContents.loadFile(path.join(uiDir, 'bookmark.html'));
    await this.browserMenuView.webContents.loadFile(path.join(uiDir, 'browser-menu.html'));
    await this.contextMenuView.webContents.loadFile(path.join(uiDir, 'context-menu.html'));
    await this.imagePreviewView.webContents.loadFile(path.join(uiDir, 'image-preview.html'));
    await this.dragShieldView.webContents.loadFile(path.join(uiDir, 'resize-shield.html'));
    await this.passwordPromptView.webContents.loadFile(path.join(uiDir, 'password-prompt.html'));
  }

  closeAllViews(): void {
    for (const v of this.allViews()) {
      if (!v.webContents.isDestroyed()) v.webContents.close();
    }
  }

  positionFind(): void {
    if (this.deps.win.isDestroyed()) return;
    const tabs = this.deps.getTabs();
    const [w] = this.deps.win.getContentSize();
    const sideW = tabs?.side ? tabs.effectiveSideWidth(w) + SASH_WIDTH : 0;
    const width = 360;
    const x = Math.max(8, w - sideW - width - 16);
    this.findView.setBounds({ x, y: 94, width, height: 58 });
  }

  setFindOverlayOpen(open: boolean): void {
    if (open && this.deps.historyConfirmation.open) return;
    this.findOverlayOpen = !!open;
    this.deps.getTabs()?.setFindOpen(this.findOverlayOpen);
    if (this.findOverlayOpen) {
      this.setOmniboxOpen(false);
      this.setBookmarkOpen(false);
      this.setBrowserMenuOpen(false);
      this.deps.win.contentView.addChildView(this.findView);
      this.positionFind();
      this.findView.setVisible(true);
      this.findView.webContents.focus();
      this.findView.webContents.send('app:event', { type: 'find-focus' });
    } else {
      this.findView.setVisible(false);
    }
  }

  positionBookmark(): void {
    if (this.deps.win.isDestroyed()) return;
    const [w] = this.deps.win.getContentSize();
    const width = 340;
    const anchor = this.bookmarkAnchorRight || w - 220;
    const x = Math.max(8, Math.min(w - width - 8, Math.round(anchor - width + 18)));
    this.bookmarkView.setBounds({ x, y: 84, width, height: 340 });
  }

  setBookmarkOpen(open: boolean, anchorRight?: number): void {
    if (open && this.deps.historyConfirmation.open) return;
    if (typeof anchorRight === 'number' && Number.isFinite(anchorRight)) this.bookmarkAnchorRight = anchorRight;
    this.bookmarkOpen = !!open;
    if (this.bookmarkOpen) {
      this.deps.win.contentView.addChildView(this.bookmarkView);
      this.positionBookmark();
      this.bookmarkView.setVisible(true);
      this.bookmarkView.webContents.focus();
    } else {
      this.bookmarkView.setVisible(false);
    }
  }

  positionPasswordPrompt(): void {
    if (this.deps.win.isDestroyed()) return;
    const [w, h] = this.deps.win.getContentSize();
    const width = Math.min(w, 368);
    const y = 72;
    this.passwordPromptView.setBounds({ x: w - width, y, width, height: Math.min(h - y, 270) });
  }

  setPasswordPromptOpen(open: boolean): void {
    if (open && this.deps.historyConfirmation.open) return;
    this.passwordPromptOpen = !!open;
    if (this.passwordPromptOpen) {
      this.setDownloadsOpen(false);
      this.setOmniboxOpen(false);
      this.setBookmarkOpen(false);
      this.setBrowserMenuOpen(false);
      this.deps.win.contentView.addChildView(this.passwordPromptView);
      this.positionPasswordPrompt();
      this.passwordPromptView.setVisible(true);
    } else {
      this.passwordPromptView.setVisible(false);
    }
  }

  positionBrowserMenu(): void {
    if (this.deps.win.isDestroyed()) return;
    const [w, h] = this.deps.win.getContentSize();
    const top = 88;
    const shadow = { inline: 20, top: 16, bottom: 24 };
    const width = Math.min(260, w - shadow.inline * 2);
    const height = Math.min(410, h - top - shadow.bottom);
    const rightInset = Math.max(shadow.inline, this.browserMenuRightInset);
    const left = Math.max(shadow.inline, w - width - rightInset);
    this.browserMenuView.setBounds({
      x: left - shadow.inline,
      y: top - shadow.top,
      width: width + shadow.inline * 2,
      height: height + shadow.top + shadow.bottom,
    });
  }

  setBrowserMenuOpen(open: boolean, anchorRight?: number): void {
    if (open && this.deps.historyConfirmation.open) return;
    if (typeof anchorRight === 'number' && Number.isFinite(anchorRight)) {
      this.browserMenuRightInset = this.deps.win.getContentSize()[0] - Math.round(anchorRight) + 4;
    }
    this.browserMenuOpen = !!open;
    if (this.browserMenuOpen) {
      this.deps.win.contentView.addChildView(this.browserMenuView);
      this.positionBrowserMenu();
      this.browserMenuView.setVisible(true);
      this.browserMenuView.webContents.focus();
    } else {
      this.browserMenuView.setVisible(false);
    }
  }

  setContextMenuOpen(open: boolean): void {
    if (open && this.deps.historyConfirmation.open) return;
    this.contextMenuOpen = !!open;
    if (!this.contextMenuOpen) {
      this.contextMenuState = null;
      this.contextMenuView.setVisible(false);
    }
  }

  openContextMenu(tabId: string, params: Electron.ContextMenuParams): void {
    if (this.deps.historyConfirmation.open) return;
    if (this.deps.win.isDestroyed() || this.contextMenuView.webContents.isDestroyed()) return;
    const tabs = this.deps.getTabs();
    const tab = tabs.items.find((t) => t.id === tabId);
    if (!tab || tab.view.webContents.isDestroyed()) return;
    const wc = tab.view.webContents;
    let linkHref = '';
    try {
      if (params.linkURL) linkHref = address(params.linkURL);
    } catch {}
    const selected = (params.selectionText ?? '').trim();
    const items: Array<{ type?: string; id?: string; label?: string; icon?: string; shortcut?: string; enabled?: boolean; accent?: boolean }> = [];
    if (linkHref) {
      items.push({ id: 'open-link-tab', label: '在新标签页中打开链接', icon: 'external' });
      items.push({ id: 'copy-link', label: '复制链接地址', icon: 'link' });
      items.push({ type: 'separator' });
    }
    if (params.mediaType === 'image' && params.srcURL) {
      items.push({ id: 'copy-image', label: '复制图片', icon: 'image' });
      items.push({ id: 'copy-image-url', label: '复制图片地址', icon: 'link' });
      items.push({ type: 'separator' });
    }
    if (selected) {
      items.push({ id: 'copy', label: '复制', icon: 'copy', shortcut: 'Ctrl+C' });
      items.push({ id: 'search-selection', label: `搜索“${selected.slice(0, 14)}${selected.length > 14 ? '…' : ''}”`, icon: 'search' });
      items.push({ id: 'ask-ai', label: '问问 AI 助手', icon: 'sparkle', accent: true });
      items.push({ type: 'separator' });
    }
    if (params.isEditable) {
      items.push({ id: 'cut', label: '剪切', icon: 'cut', shortcut: 'Ctrl+X', enabled: params.editFlags.canCut });
      items.push({ id: 'copy', label: '复制', icon: 'copy', shortcut: 'Ctrl+C', enabled: params.editFlags.canCopy });
      items.push({ id: 'paste', label: '粘贴', icon: 'paste', shortcut: 'Ctrl+V', enabled: params.editFlags.canPaste });
      items.push({ type: 'separator' });
    }
    items.push({ id: 'back', label: '后退', icon: 'back', shortcut: 'Alt+←', enabled: wc.navigationHistory.canGoBack() });
    items.push({ id: 'forward', label: '前进', icon: 'forward', shortcut: 'Alt+→', enabled: wc.navigationHistory.canGoForward() });
    items.push({ id: 'reload', label: '重新加载', icon: 'reload', shortcut: 'Ctrl+R', enabled: !!tab.url });
    items.push({ type: 'separator' });
    if (!selected) {
      items.push({ id: 'ask-ai', label: '问问 AI 助手', icon: 'sparkle', accent: true });
      items.push({ type: 'separator' });
    }
    items.push({ id: 'inspect', label: '检查元素', icon: 'code', shortcut: 'F12' });
    const itemCount = items.filter((i) => i.type !== 'separator').length;
    const sepCount = items.length - itemCount;
    const width = 264;
    const height = itemCount * 33 + sepCount * 9 + 22;
    const [w, h] = this.deps.win.getContentSize();
    const sideW = tabs.side ? tabs.effectiveSideWidth(w) + SASH_WIDTH : 0;
    const maxW = Math.max(width + 8, w - sideW);
    let x = Math.round(params.x);
    let y = Math.round(params.y + 88);
    if (x + width > maxW - 4) x = Math.max(4, x - width);
    if (y + height > h - 4) y = Math.max(4, y - height);
    x = Math.max(4, Math.min(maxW - width - 4, x));
    y = Math.max(4, Math.min(h - height - 4, y));
    this.contextMenuState = { tabId, x: params.x, y: params.y, linkHref, srcURL: params.srcURL || '', selected };
    this.setDownloadsOpen(false);
    this.setOmniboxOpen(false);
    this.setBookmarkOpen(false);
    this.setBrowserMenuOpen(false);
    this.contextMenuView.webContents.send('app:event', { type: 'context-menu-data', items });
    this.deps.win.contentView.addChildView(this.contextMenuView);
    this.contextMenuView.setBounds({ x, y, width, height });
    this.contextMenuOpen = true;
    this.contextMenuView.setVisible(true);
    this.contextMenuView.webContents.focus();
  }

  positionOmnibox(): void {
    if (this.deps.win.isDestroyed()) return;
    const [w] = this.deps.win.getContentSize();
    const width = Math.max(300, Math.min(w, Math.round(this.omniboxBounds.width)));
    const x = Math.max(0, Math.min(w - width, Math.round(this.omniboxBounds.x)));
    const height = Math.max(76, Math.min(390, Math.round(this.omniboxBounds.height)));
    this.omniboxView.setBounds({ x, y: Math.round(this.omniboxBounds.y), width, height });
  }

  async refreshOmnibox(query: string): Promise<void> {
    this.lastOmniboxQuery = query;
    const direct = buildOmniboxDirectSuggestion(query);
    const currentProfile = this.deps.getCurrentProfile();
    const res = !currentProfile
      ? { searchHistory: [], bookmarks: [], history: [] }
      : await this.deps.repository.call('omniboxSuggest', { profileId: currentProfile.id, query });
    const items = rankOmniboxSuggestions({
      query,
      direct,
      openTabs: this.deps.getTabs().state(),
      searchHistory: res.searchHistory ?? [],
      bookmarks: res.bookmarks ?? [],
      history: res.history ?? [],
      maxItems: 8,
    });
    if (!items.length) {
      this.setOmniboxOpen(false);
      return;
    }
    this.omniboxBounds.height = Math.min(380, items.length * 40 + 44);
    if (!this.omniboxView.webContents.isDestroyed()) {
      this.omniboxView.webContents.send('app:event', { type: 'omnibox-data', query, items });
    }
    this.setOmniboxOpen(true);
  }

  setOmniboxOpen(open: boolean): void {
    if (open && this.deps.historyConfirmation.open) return;
    this.omniboxOpen = !!open;
    if (this.omniboxOpen) {
      this.deps.win.contentView.addChildView(this.omniboxView);
      this.positionOmnibox();
      this.omniboxView.setVisible(true);
    } else {
      this.omniboxHold = false;
      this.omniboxView.setVisible(false);
    }
  }

  positionImagePreview(): void {
    if (this.deps.win.isDestroyed()) return;
    const [w, h] = this.deps.win.getContentSize();
    this.imagePreviewView.setBounds({ x: 0, y: 0, width: w, height: h });
  }

  positionDragShield(): void {
    if (this.deps.win.isDestroyed()) return;
    const [w, h] = this.deps.win.getContentSize();
    this.dragShieldView.setBounds({ x: 0, y: 88, width: w, height: Math.max(0, h - 88) });
  }

  startSideDrag(startScreenX: number): number {
    const tabs = this.deps.getTabs();
    if (this.deps.historyConfirmation.open) return 0;
    if (!tabs.side || this.deps.win.isDestroyed()) return tabs.sideWidth;
    const [w] = this.deps.win.getContentSize();
    const startWidth = tabs.effectiveSideWidth(w) || tabs.sideWidth;
    const maxWidth = Math.min(MAX_SIDE_WIDTH, Math.max(MIN_SIDE_WIDTH, w - MIN_WORKSPACE_WIDTH - SASH_WIDTH));
    this.sideDragActive = true;
    this.deps.win.contentView.addChildView(this.dragShieldView);
    this.positionDragShield();
    this.dragShieldView.setVisible(true);
    if (!this.dragShieldView.webContents.isDestroyed()) {
      this.dragShieldView.webContents.send('app:event', {
        type: 'side-drag-start',
        startScreenX: Number(startScreenX) || 0,
        startWidth,
        contentWidth: w,
        minWidth: MIN_SIDE_WIDTH,
        maxWidth,
        sashWidth: SASH_WIDTH,
      });
    }
    return startWidth;
  }

  stopSideDrag(commitWidth?: number, save = true): void {
    if (!this.sideDragActive) return;
    this.sideDragActive = false;
    this.dragShieldView.setVisible(false);
    if (!this.dragShieldView.webContents.isDestroyed()) {
      this.dragShieldView.webContents.send('app:event', { type: 'side-drag-stop' });
    }
    const tabs = this.deps.getTabs();
    if (typeof commitWidth === 'number' && Number.isFinite(commitWidth) && !this.deps.win.isDestroyed()) {
      const [w] = this.deps.win.getContentSize();
      tabs.sideWidth = clampSideWidth(commitWidth, w);
      tabs.layout();
      if (this.findOverlayOpen) this.positionFind();
    }
    if (!this.deps.win.webContents.isDestroyed()) {
      this.deps.win.webContents.send('app:event', {
        type: 'side-resize-end',
        width: tabs.effectiveSideWidth() || tabs.sideWidth,
        save,
      });
    }
  }

  setImagePreviewOpen(open: boolean): void {
    if (open && this.deps.historyConfirmation.open) return;
    this.imagePreviewOpen = !!open;
    if (this.imagePreviewOpen) {
      this.deps.win.contentView.addChildView(this.imagePreviewView);
      this.positionImagePreview();
      this.imagePreviewView.setVisible(true);
      this.imagePreviewView.webContents.focus();
    } else {
      this.imagePreviewView.setVisible(false);
      if (!this.imagePreviewView.webContents.isDestroyed()) {
        this.imagePreviewView.webContents.send('app:event', { type: 'image-preview-clear' });
      }
    }
  }

  positionDownloads(): void {
    if (this.deps.win.isDestroyed()) return;
    const [w] = this.deps.win.getContentSize();
    const width = 348;
    const height = Math.min(410, Math.max(96, this.downloadsHeight + 24));
    const anchor = this.downloadsAnchorRight || w - 150;
    const x = Math.max(8, Math.min(w - width - 8, Math.round(anchor - width + 14)));
    this.downloadsView.setBounds({ x, y: 84, width, height });
  }

  setDownloadsOpen(open: boolean, anchorRight?: number): void {
    if (open && this.deps.historyConfirmation.open) return;
    if (typeof anchorRight === 'number' && Number.isFinite(anchorRight)) this.downloadsAnchorRight = anchorRight;
    this.downloadsOpen = !!open;
    if (this.downloadsOpen) {
      this.deps.win.contentView.addChildView(this.downloadsView);
      this.positionDownloads();
      this.downloadsView.setVisible(true);
    } else {
      this.downloadsView.setVisible(false);
    }
    this.deps.emit();
  }

  raiseAll(): void {
    const cv = this.deps.win.contentView;
    if (this.downloadsOpen) cv.addChildView(this.downloadsView);
    if (this.omniboxOpen) cv.addChildView(this.omniboxView);
    if (this.findOverlayOpen) cv.addChildView(this.findView);
    if (this.bookmarkOpen) cv.addChildView(this.bookmarkView);
    if (this.browserMenuOpen) cv.addChildView(this.browserMenuView);
    if (this.contextMenuOpen) cv.addChildView(this.contextMenuView);
    if (this.imagePreviewOpen) cv.addChildView(this.imagePreviewView);
    if (this.passwordPromptOpen) cv.addChildView(this.passwordPromptView);
    this.deps.historyConfirmation.raise();
  }

  closeTransientPopups(): void {
    if (this.downloadsOpen) this.setDownloadsOpen(false);
    if (this.omniboxOpen) this.setOmniboxOpen(false);
    if (this.bookmarkOpen) this.setBookmarkOpen(false);
    if (this.browserMenuOpen) this.setBrowserMenuOpen(false);
    if (this.contextMenuOpen) this.setContextMenuOpen(false);
  }

  closeAllForModal(): void {
    this.stopSideDrag();
    this.setDownloadsOpen(false);
    this.setOmniboxOpen(false);
    this.setFindOverlayOpen(false);
    this.setBookmarkOpen(false);
    this.setContextMenuOpen(false);
    this.setBrowserMenuOpen(false);
    this.setImagePreviewOpen(false);
    this.setPasswordPromptOpen(false);
  }

  repositionVisible(): void {
    if (this.downloadsOpen) this.positionDownloads();
    if (this.findOverlayOpen) this.positionFind();
    if (this.bookmarkOpen) this.positionBookmark();
    if (this.passwordPromptOpen) this.positionPasswordPrompt();
    if (this.browserMenuOpen) this.positionBrowserMenu();
    if (this.contextMenuOpen) this.setContextMenuOpen(false);
    if (this.imagePreviewOpen) this.positionImagePreview();
    if (this.sideDragActive) this.positionDragShield();
  }

  handleBlur(): void {
    if (this.downloadsOpen) this.setDownloadsOpen(false);
    if (this.omniboxOpen) this.setOmniboxOpen(false);
    if (this.contextMenuOpen) this.setContextMenuOpen(false);
    if (this.sideDragActive) this.stopSideDrag(undefined, true);
  }
}
