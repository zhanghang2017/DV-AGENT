import { BrowserWindow, Menu, clipboard, dialog, ipcMain, safeStorage, session, shell } from 'electron';
import { constants as fsConstants } from 'node:fs';
import { access, mkdir, rm } from 'node:fs/promises';
import path from 'node:path';
import type { ArtifactsStore } from './artifacts.js';
import type { DesktopApplication } from './application.js';
import type { ChatImages } from './chat-images.js';
import type { DownloadManager } from './downloads.js';
import { FILESYSTEM_ID, filesystemDirectory } from './filesystem.js';
import type { HistoryConfirmation } from './history-confirmation.js';
import type { DesktopHost } from './host.js';
import type { OverlayManager } from './overlay-manager.js';
import type { PasswordManager } from './password-manager.js';
import type { Repository } from './repository.js';
import { configureSearchEngine, searchURL } from './search-url.js';
import { configureSearchProvider, type SearchProviderConfig } from './web-tools.js';
import type { ModalCredentials } from './workspace-exec.js';
import type { TabStore } from './tab-store.js';
import { address, buildTabContext, clampSideWidth, isInternalUrl, type Tabs } from './tabs.js';
import type { ToolResults } from './tool-results.js';

function encryptSearchKey(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return '';
  if (safeStorage.isEncryptionAvailable()) {
    return 'enc:' + safeStorage.encryptString(trimmed).toString('base64');
  }
  return 'raw:' + Buffer.from(trimmed, 'utf8').toString('base64');
}

function decryptSearchKey(stored: string): string {
  if (!stored) return '';
  try {
    if (stored.startsWith('enc:') && safeStorage.isEncryptionAvailable()) {
      return safeStorage.decryptString(Buffer.from(stored.slice(4), 'base64'));
    }
    if (stored.startsWith('raw:')) {
      return Buffer.from(stored.slice(4), 'base64').toString('utf8');
    }
  } catch {
    return '';
  }
  return '';
}

export async function readAiServicePrefs(repository: Repository) {
  const config = await repository.call('aiCredentialPreviewConfig') as {
    prefs: {
      searchProvider: string;
      searchProviderEnabled: boolean;
      searchProviderBaseUrl: string;
      hasSearchProviderKey: boolean;
      modalEnabled: boolean;
      hasModalCredentials: boolean;
    };
    searchKeys: Record<string, string>;
    modalTokenId: string;
    modalTokenSecret: string;
  };
  const preview = (stored: string) => {
    if (!stored) return '';
    const characters = Array.from(decryptSearchKey(stored));
    return '••••••••' + (characters.length > 4 ? characters.slice(-4).join('') : '');
  };
  return {
    ...config.prefs,
    searchProviderKeyPreviews: Object.fromEntries(
      Object.entries(config.searchKeys).map(([provider, stored]) => [provider, preview(stored)]),
    ),
    modalTokenIdPreview: preview(config.modalTokenId),
    modalTokenSecretPreview: preview(config.modalTokenSecret),
  };
}

export async function syncSearchProviderRuntime(repository: Repository): Promise<void> {
  const cfg = await repository.call('searchProviderRuntimeConfig').catch(() => null);
  if (!cfg) {
    configureSearchProvider(null);
    return;
  }
  const provider = cfg.provider as SearchProviderConfig['provider'];
  configureSearchProvider({
    enabled: !!cfg.enabled,
    provider,
    baseUrl: typeof cfg.baseUrl === 'string' ? cfg.baseUrl : '',
    apiKey: decryptSearchKey(typeof cfg.apiKeyEnc === 'string' ? cfg.apiKeyEnc : ''),
  });
}

export async function syncModalRuntime(
  repository: Repository,
  host: DesktopHost,
  envCredentials: ModalCredentials,
): Promise<boolean> {
  const cfg = await repository.call('modalRuntimeConfig').catch(() => null);
  const enabled = cfg ? cfg.enabled !== false : true;
  if (process.env.DV_AGENT_SMOKE === '1' && process.env.DV_AGENT_TEST_MODAL !== '1') {
    host.sandbox.reconfigure({}, enabled);
    return enabled;
  }
  const tokenId = decryptSearchKey(typeof cfg?.tokenIdEnc === 'string' ? cfg.tokenIdEnc : '') || envCredentials.tokenId;
  const tokenSecret = decryptSearchKey(typeof cfg?.tokenSecretEnc === 'string' ? cfg.tokenSecretEnc : '') || envCredentials.tokenSecret;
  host.sandbox.reconfigure(tokenId && tokenSecret ? { tokenId, tokenSecret } : {}, enabled);
  return enabled;
}

export interface MainIpcContext {
  win: BrowserWindow;
  profileDir: string;
  development: boolean;
  getDev: () => { restore: () => any; rendererReady: () => any; updating?: boolean } | undefined;
  getQuitting: () => boolean;
  getProfileChanging: () => boolean;
  getCurrentProfile: () => any;
  setCurrentProfile: (profile: any) => void;
  getProfiles: () => any[];
  setProfiles: (profiles: any[]) => void;
  setNeedsProfileOnboarding: (value: boolean) => void;
  activePartition: () => string;
  activeDownloadDir: () => string;
  autofillAndDownloadPrefs: {
    passwordSavePrompt: boolean;
    passwordAutoFill: boolean;
    downloadDir: string;
    downloadAskSave: boolean;
  };
  tabs: Tabs;
  tabStore: TabStore;
  repository: Repository;
  service: DesktopApplication;
  host: DesktopHost;
  downloads: DownloadManager;
  passwords: PasswordManager;
  images: ChatImages;
  toolResults: ToolResults;
  artifacts: ArtifactsStore;
  overlays: OverlayManager;
  historyConfirmation: HistoryConfirmation;
  bookmarkedUrls: Set<string>;
  syncBookmarkedUrls: () => Promise<void>;
  emit: (event?: any) => void;
  snapshot: () => Promise<any>;
  changeProfile: <T>(change: () => Promise<T>) => Promise<T>;
  openIncognitoWindow: () => void;
  prepareModal: () => void;
  modalEnvCredentials: ModalCredentials;
  syncAiPrefs: () => Promise<unknown>;
  incognitoHandlers: Map<Electron.WebContents, (method: string, args: any, frame: Electron.WebFrameMain | null) => Promise<any>>;
  getAiFloatWin: () => BrowserWindow | undefined;
  setAiFloatWin: (win: BrowserWindow | undefined) => void;
  getAiFloatPinned: () => boolean;
  setAiFloatPinned: (pinned: boolean) => void;
  getAiFloatBounds: () => { width: number; height: number };
  setAiFloatBounds: (bounds: { width: number; height: number }) => void;
  uiDir: string;
  panelPreloadPath: string;
}

const getId = (value: any) => {
  if (typeof value !== 'string' || value.length > 100) throw new Error('无效 ID');
  return value;
};

const aiMethods = new Set([
  'model.save',
  'model.remove',
  'model.test',
  'skill.toggle',
  'skill.read',
  'skill.remove',
  'mcp.save',
  'mcp.tools.classify',
  'mcp.test',
  'mcp.toggle',
  'mcp.remove',
  'tools.limit',
  'execution.limits',
  'chat.new',
  'chat.remove',
  'chat.removeMany',
  'chat.compact',
  'chat.pin',
  'chat.list',
  'chat.get',
  'chat.select',
  'run.list',
  'run.get',
  'run.plan.confirm',
  'run.interaction.respond',
  'run.handoff.start',
  'artifact.open',
  'artifact.reveal',
  'artifact.saveCopy',
]);
const downloadMethods = new Set(['state', 'download.cancel', 'download.open', 'download.reveal', 'download.clear', 'downloads.toggle', 'downloads.resize']);
const omniboxMethods = new Set(['omnibox.pick', 'omnibox.preview', 'omnibox.close', 'omnibox.hold', 'omnibox.remove']);
const findMethods = new Set(['find.query', 'find.open']);
const bookmarkMethods = new Set(['bookmark.save', 'bookmark.toggle', 'bookmark.remove', 'bookmark.folder.create', 'bookmark.popover']);
const passwordMethods = new Set(['login.save', 'login.neverSave', 'login.prompt.close']);
const menuMethods = new Set(['browser.menu', 'tab.new', 'tab.zoom', 'devtools.toggle', 'find.open', 'downloads.toggle', 'settings', 'window.newIncognito']);
const contextMethods = new Set(['context.action', 'context.close']);
const sideResizeMethods = new Set(['side.resize', 'side.resize.end']);

const frameMatchesOrigin = (frameUrl: string | undefined, rawOrigin: unknown) => {
  if (!frameUrl || typeof rawOrigin !== 'string') return false;
  try {
    const u = new URL(frameUrl);
    return (u.protocol === 'http:' || u.protocol === 'https:') && u.origin === rawOrigin;
  } catch {
    return false;
  }
};

export function registerMainIpcHandlers(ctx: MainIpcContext): void {
  const { win, tabs, tabStore, repository, service, host, downloads, passwords, images, toolResults, artifacts, overlays, historyConfirmation } = ctx;
  const planConfirmQueues = new Map<string, Promise<unknown>>();

  ipcMain.on('page:login-submit', (event, payload) => {
    const currentProfile = ctx.getCurrentProfile();
    if (ctx.getQuitting() || !currentProfile || !ctx.autofillAndDownloadPrefs.passwordSavePrompt) return;
    if (!frameMatchesOrigin(event.senderFrame?.url, payload?.origin)) return;
    const tab = tabs.items.find((t) => t.view.webContents === event.sender);
    if (!tab) return;
    void passwords.stageSubmission(tab.id, currentProfile.id, payload ?? {}).catch(() => {});
  });

  ipcMain.handle('page:login-candidates', async (event, payload) => {
    const currentProfile = ctx.getCurrentProfile();
    if (ctx.getQuitting() || !currentProfile || !ctx.autofillAndDownloadPrefs.passwordAutoFill) return { items: [], neverSave: false };
    if (!frameMatchesOrigin(event.senderFrame?.url, payload?.origin)) return { items: [], neverSave: false };
    const tab = tabs.items.find((t) => t.view.webContents === event.sender);
    if (!tab) return { items: [], neverSave: false };
    return passwords.candidates(currentProfile.id, payload?.origin);
  });

  ipcMain.handle('page:login-fill', async (event, payload) => {
    const currentProfile = ctx.getCurrentProfile();
    if (ctx.getQuitting() || !currentProfile) return null;
    if (!frameMatchesOrigin(event.senderFrame?.url, payload?.origin)) return null;
    const tab = tabs.items.find((t) => t.view.webContents === event.sender);
    if (!tab) return null;
    const res = await passwords.reveal(currentProfile.id, String(payload?.id ?? ''), true).catch(() => null);
    if (!res || res.origin !== String(payload?.origin ?? '')) return null;
    return { username: res.username, password: res.password };
  });

  ipcMain.handle('app:invoke', async (event, method: string, args: any = {}) => {
    if (ctx.getQuitting()) return;
    const incognitoHandler = ctx.incognitoHandlers.get(event.sender);
    if (incognitoHandler) {
      if (event.senderFrame !== event.sender.mainFrame) throw new Error('Untrusted caller');
      if (!args || typeof args !== 'object' || Array.isArray(args)) throw new Error('无效参数');
      return incognitoHandler(method, args, event.senderFrame);
    }
    if (event.sender === historyConfirmation.view.webContents) {
      return historyConfirmation.handleInvoke(event.sender, event.senderFrame, method, args);
    }
    const aiFloatWin = ctx.getAiFloatWin();
    const isMain = event.sender === win.webContents && event.senderFrame === win.webContents.mainFrame;
    const isAiFloat = !!aiFloatWin && !aiFloatWin.isDestroyed() && event.sender === aiFloatWin.webContents && event.senderFrame === aiFloatWin.webContents.mainFrame;
    const isDownloads = event.sender === overlays.downloadsView.webContents && event.senderFrame === overlays.downloadsView.webContents.mainFrame;
    const isOmnibox = event.sender === overlays.omniboxView.webContents && event.senderFrame === overlays.omniboxView.webContents.mainFrame;
    const isFind = event.sender === overlays.findView.webContents && event.senderFrame === overlays.findView.webContents.mainFrame;
    const isBookmark = event.sender === overlays.bookmarkView.webContents && event.senderFrame === overlays.bookmarkView.webContents.mainFrame;
    const isPasswordPrompt = event.sender === overlays.passwordPromptView.webContents && event.senderFrame === overlays.passwordPromptView.webContents.mainFrame;
    const isBrowserMenu = event.sender === overlays.browserMenuView.webContents && event.senderFrame === overlays.browserMenuView.webContents.mainFrame;
    const isContextMenu = event.sender === overlays.contextMenuView.webContents && event.senderFrame === overlays.contextMenuView.webContents.mainFrame;
    const isImagePreview = event.sender === overlays.imagePreviewView.webContents && event.senderFrame === overlays.imagePreviewView.webContents.mainFrame;
    const isDragShield = event.sender === overlays.dragShieldView.webContents && event.senderFrame === overlays.dragShieldView.webContents.mainFrame;
    if (
      !isMain &&
      !isAiFloat &&
      !(isDownloads && downloadMethods.has(method)) &&
      !(isOmnibox && omniboxMethods.has(method)) &&
      !(isFind && findMethods.has(method)) &&
      !(isBookmark && bookmarkMethods.has(method)) &&
      !(isPasswordPrompt && passwordMethods.has(method)) &&
      !(isBrowserMenu && menuMethods.has(method)) &&
      !(isContextMenu && contextMethods.has(method)) &&
      !(isImagePreview && method === 'image.preview.close') &&
      !(isDragShield && sideResizeMethods.has(method))
    ) {
      throw new Error('Untrusted caller');
    }
    if (!args || typeof args !== 'object' || Array.isArray(args)) throw new Error('无效参数');
    if (method === 'model.key.get' || method === 'mcp.secrets.get') return service.request(method, args);
    const dev = ctx.getDev();
    if (method === 'dev.restore' && ctx.development) return dev?.restore() ?? null;
    if (method === 'dev.ready' && ctx.development) return dev?.rendererReady() ?? false;
    if (dev?.updating && ['chat.send', 'run.start', 'backend.restart'].includes(method)) throw new Error('开发代码正在更新，请稍后重试');

    const currentProfile = ctx.getCurrentProfile();
    switch (method) {
      case 'state':
        return ctx.snapshot();
      case 'history.confirm.delete': {
        if (!isMain || ctx.getProfileChanging() || args.expectedProfileId !== (currentProfile?.id ?? '')) return false;
        overlays.closeAllForModal();
        return historyConfirmation.ask(args);
      }
      case 'tab.new':
        return tabs.create(typeof args?.url === 'string' && args.url ? address(args.url) : '');
      case 'tab.select':
        return tabs.select(getId(args.id));
      case 'tab.close':
        return tabs.close(getId(args.id));
      case 'tab.menu': {
        const id = getId(args.id);
        const tab = tabs.get(id);
        const index = tabs.items.indexOf(tab);
        Menu.buildFromTemplate([
          { label: '在右侧新建标签页', click: () => tabs.create('', { afterId: id }) },
          { type: 'separator' },
          { label: '重新加载', enabled: !!tab.url && !isInternalUrl(tab.url), click: () => tabs.reload(id) },
          { label: '复制标签页', click: () => tabs.duplicate(id) },
          { type: 'separator' },
          { label: '关闭标签页', click: () => tabs.close(id) },
          { label: '关闭其他标签页', enabled: tabs.items.length > 1, click: () => tabs.closeOthers(id) },
          { label: '关闭右侧标签页', enabled: index >= 0 && index < tabs.items.length - 1, click: () => tabs.closeRight(id) },
        ]).popup({ window: win });
        return;
      }
      case 'navigate':
        overlays.setOmniboxOpen(false);
        if (typeof args.url !== 'string') throw new Error('无效网址');
        return tabs.navigate(tabs.active, args.url);
      case 'navigation':
        return tabs.action(String(args.action));
      case 'cert.proceed':
        return tabs.proceedUnsafe(typeof args.tabId === 'string' && args.tabId ? args.tabId : undefined);
      case 'cert.back':
        tabs.backToSafety(typeof args.tabId === 'string' && args.tabId ? args.tabId : undefined);
        return true;
      case 'find.open':
        overlays.setFindOverlayOpen(!!args.open);
        return overlays.findOverlayOpen;
      case 'find.query':
        return tabs.find(String(args.text ?? ''), args.forward !== false, !!args.findNext);
      case 'tab.zoom': {
        const mode = args.mode === 'in' || args.mode === 'out' ? args.mode : 'reset';
        const factor = tabs.zoom(mode);
        const active = tabs.items.find((t) => t.id === tabs.active);
        const hasPage = !!active?.url && !isInternalUrl(active.url);
        if (overlays.browserMenuOpen && !overlays.browserMenuView.webContents.isDestroyed()) {
          overlays.browserMenuView.webContents.send('app:event', { type: 'menu-data', zoom: Math.round(factor * 100), hasPage });
        }
        return factor;
      }
      case 'devtools.toggle':
        overlays.setBrowserMenuOpen(false);
        tabs.toggleDevTools();
        return;
      case 'history.list':
        return !currentProfile ? { items: [] } : repository.call('historyList', { ...args, profileId: currentProfile.id });
      case 'history.remove':
        return !currentProfile ? true : repository.call('historyRemove', { ...args, profileId: currentProfile.id });
      case 'history.clear':
        return !currentProfile ? true : repository.call('historyClear', { profileId: currentProfile.id });
      case 'searchHistory.list':
        return !currentProfile ? { items: [] } : repository.call('searchHistoryList', { ...args, profileId: currentProfile.id });
      case 'searchHistory.remove':
        return !currentProfile ? true : repository.call('searchHistoryRemove', { ...args, profileId: currentProfile.id });
      case 'searchHistory.clear':
        return !currentProfile ? true : repository.call('searchHistoryClear', { profileId: currentProfile.id });
      case 'bookmark.list':
        return !currentProfile ? { folders: [], items: [] } : repository.call('bookmarkList', { ...args, profileId: currentProfile.id });
      case 'bookmark.save': {
        if (!currentProfile) throw new Error('无痕模式不支持保存书签');
        const res = await repository.call('bookmarkSave', { ...args, profileId: currentProfile.id });
        await ctx.syncBookmarkedUrls();
        ctx.emit();
        return res;
      }
      case 'bookmark.toggle': {
        if (!currentProfile) throw new Error('无痕模式不支持保存书签');
        const res = await repository.call('bookmarkToggle', { ...args, profileId: currentProfile.id });
        await ctx.syncBookmarkedUrls();
        ctx.emit();
        return res;
      }
      case 'bookmark.remove': {
        if (!currentProfile) return false;
        const res = await repository.call('bookmarkRemove', { ...args, profileId: currentProfile.id });
        await ctx.syncBookmarkedUrls();
        ctx.emit();
        return res;
      }
      case 'bookmark.move': {
        if (!currentProfile) return false;
        const res = await repository.call('bookmarkMove', { ...args, profileId: currentProfile.id });
        ctx.emit();
        return res;
      }
      case 'bookmark.folder.create': {
        if (!currentProfile) throw new Error('无痕模式不支持新建文件夹');
        const res = await repository.call('bookmarkFolderCreate', { ...args, profileId: currentProfile.id });
        ctx.emit();
        return res;
      }
      case 'bookmark.folder.rename': {
        if (!currentProfile) return false;
        const res = await repository.call('bookmarkFolderRename', { ...args, profileId: currentProfile.id });
        ctx.emit();
        return res;
      }
      case 'bookmark.folder.remove': {
        if (!currentProfile) return false;
        const res = await repository.call('bookmarkFolderRemove', { ...args, profileId: currentProfile.id });
        await ctx.syncBookmarkedUrls();
        ctx.emit();
        return res;
      }
      case 'bookmark.popover': {
        if (!args.open) {
          overlays.setBookmarkOpen(false);
          return false;
        }
        if (!currentProfile) return false;
        const active = tabs.items.find((t) => t.id === tabs.active);
        if (!active?.url || isInternalUrl(active.url)) return false;
        overlays.setDownloadsOpen(false);
        overlays.setOmniboxOpen(false);
        overlays.setBrowserMenuOpen(false);
        const already = ctx.bookmarkedUrls.has(active.url);
        if (!already) {
          await repository.call('bookmarkSave', { profileId: currentProfile.id, url: active.url, title: active.title, folderId: `${currentProfile.id}:bar` });
          await ctx.syncBookmarkedUrls();
          ctx.emit();
        }
        const [saved, list] = await Promise.all([
          repository.call('bookmarkGet', { profileId: currentProfile.id, url: active.url }),
          repository.call('bookmarkList', { profileId: currentProfile.id }),
        ]);
        if (!overlays.bookmarkView.webContents.isDestroyed()) {
          overlays.bookmarkView.webContents.send('app:event', {
            type: 'bookmark-data',
            url: active.url,
            title: saved?.title ?? active.title,
            folderId: saved?.folderId ?? `${currentProfile.id}:bar`,
            folders: list?.folders ?? [],
            isNew: !already,
          });
        }
        overlays.setBookmarkOpen(true, args.anchorRight);
        return true;
      }
      case 'profile.list':
        return ctx.getProfiles();
      case 'profile.create':
        return ctx.changeProfile(async () => {
          if (ctx.getCurrentProfile()) await tabStore.save();
          const created = await repository.call('profileCreate', args);
          ctx.setProfiles(await repository.call('profileList'));
          ctx.setCurrentProfile(created);
          ctx.setNeedsProfileOnboarding(false);
          await tabStore.load(created.id);
          service.setProfileContext(created.id);
          await ctx.syncBookmarkedUrls();
          tabs.resetForProfile();
          ctx.emit();
          return created;
        });
      case 'profile.update': {
        const updated = await repository.call('profileUpdate', args);
        ctx.setProfiles(await repository.call('profileList'));
        if (ctx.getCurrentProfile()?.id === updated.id) ctx.setCurrentProfile(updated);
        ctx.emit();
        return updated;
      }
      case 'profile.select':
        return ctx.changeProfile(async () => {
          if (ctx.getCurrentProfile()) await tabStore.save();
          const selected = await repository.call('profileSelect', { id: getId(args.id) });
          ctx.setProfiles(await repository.call('profileList'));
          ctx.setCurrentProfile(selected);
          ctx.setNeedsProfileOnboarding(false);
          await tabStore.load(selected.id);
          service.setProfileContext(selected.id);
          await ctx.syncBookmarkedUrls();
          tabs.resetForProfile();
          ctx.emit();
          return selected;
        });
      case 'window.newIncognito': {
        ctx.openIncognitoWindow();
        return true;
      }
      case 'profile.delete':
        return ctx.changeProfile(async () => {
          const targetId = getId(args.id);
          const res = await repository.call('profileDelete', { id: targetId });
          const partFolder = String(res.partitionName || '').replace(/^persist:/, '');
          for (const cid of res.deletedChatIds ?? []) {
            await images.removeChat(cid).catch(() => {});
            await toolResults.removeChat(cid).catch(() => {});
            await artifacts.removeChat(cid).catch(() => {});
          }
          const profiles = await repository.call('profileList');
          ctx.setProfiles(profiles);
          const nextProfile = res.nextActiveProfileId ? profiles.find((p: any) => p.id === res.nextActiveProfileId) ?? profiles[0] ?? null : null;
          ctx.setCurrentProfile(nextProfile);
          ctx.setNeedsProfileOnboarding(!nextProfile);
          if (nextProfile) {
            await tabStore.load(nextProfile.id);
            service.setProfileContext(nextProfile.id);
          } else {
            tabStore.tabs = { urls: [], items: [], active: 0 };
            tabStore.profileId = '';
            service.setProfileContext('');
          }
          await ctx.syncBookmarkedUrls();
          tabs.resetForProfile();
          ctx.emit();
          if (partFolder) {
            const targetSess = session.fromPartition(`persist:${partFolder}`);
            await targetSess.clearStorageData().catch(() => {});
            await targetSess.clearCache().catch(() => {});
            await rm(path.join(ctx.profileDir, 'Partitions', partFolder), { recursive: true, force: true }).catch(() => {});
          }
          return res;
        });
      case 'browser.prefs.setSearchEngine': {
        const saved = await repository.call('searchEngineSet', args);
        configureSearchEngine(saved.engine, saved.customUrl);
        ctx.emit();
        return saved;
      }
      case 'browser.prefs.setSearchProvider': {
        const rawKey = typeof args.apiKey === 'string' ? args.apiKey.trim() : '';
        const payload = {
          enabled: args.enabled,
          provider: args.provider,
          baseUrl: args.baseUrl,
          clearKey: !!args.clearKey,
          ...(rawKey && !args.clearKey ? { apiKeyEnc: encryptSearchKey(rawKey) } : {}),
        };
        await repository.call('searchProviderSet', payload);
        await syncSearchProviderRuntime(repository);
        const saved = await ctx.syncAiPrefs();
        ctx.emit();
        return saved;
      }
      case 'ai.prefs.setModal': {
        const rawTokenId = typeof args.tokenId === 'string' ? args.tokenId.trim() : '';
        const rawTokenSecret = typeof args.tokenSecret === 'string' ? args.tokenSecret.trim() : '';
        await repository.call('modalSet', {
          enabled: args.enabled,
          clearCredentials: !!args.clearCredentials,
          ...(rawTokenId && !args.clearCredentials ? { tokenIdEnc: encryptSearchKey(rawTokenId) } : {}),
          ...(rawTokenSecret && !args.clearCredentials ? { tokenSecretEnc: encryptSearchKey(rawTokenSecret) } : {}),
        });
        const enabled = await syncModalRuntime(repository, host, ctx.modalEnvCredentials);
        const saved = await ctx.syncAiPrefs();
        if (enabled && ctx.tabs.side) ctx.prepareModal();
        ctx.emit();
        return saved;
      }
      case 'browser.prefs.setAutofill': {
        const saved = await repository.call('autofillPrefsSet', args);
        ctx.autofillAndDownloadPrefs.passwordSavePrompt = saved.passwordSavePrompt !== false;
        ctx.autofillAndDownloadPrefs.passwordAutoFill = saved.passwordAutoFill !== false;
        ctx.emit();
        return saved;
      }
      case 'browser.prefs.setDownloads': {
        const nextDir = typeof args.downloadDir === 'string' ? args.downloadDir.trim() : undefined;
        if (nextDir) {
          try {
            await mkdir(nextDir, { recursive: true });
            await access(nextDir, fsConstants.W_OK);
          } catch {
            throw new Error('所选下载目录不存在或不可写入');
          }
        }
        const saved = await repository.call('downloadPrefsSet', {
          ...(nextDir !== undefined ? { downloadDir: nextDir } : {}),
          ...(typeof args.askSave === 'boolean' ? { askSave: args.askSave } : {}),
        });
        ctx.autofillAndDownloadPrefs.downloadDir = saved.downloadDir || '';
        ctx.autofillAndDownloadPrefs.downloadAskSave = !!saved.downloadAskSave;
        ctx.emit();
        return saved;
      }
      case 'browser.downloads.chooseDir': {
        const result = await dialog.showOpenDialog(win, {
          title: '选择默认下载位置',
          defaultPath: ctx.activeDownloadDir(),
          properties: ['openDirectory', 'createDirectory'],
        });
        if (result.canceled || !result.filePaths?.[0]) return null;
        const chosen = result.filePaths[0];
        try {
          await mkdir(chosen, { recursive: true });
          await access(chosen, fsConstants.W_OK);
        } catch {
          throw new Error('所选下载目录不可写入');
        }
        const saved = await repository.call('downloadPrefsSet', { downloadDir: chosen });
        ctx.autofillAndDownloadPrefs.downloadDir = saved.downloadDir || '';
        ctx.emit();
        return saved;
      }
      case 'browser.downloads.openDir': {
        const dir = ctx.activeDownloadDir();
        await mkdir(dir, { recursive: true });
        await shell.openPath(dir);
        return true;
      }
      case 'login.list':
        return passwords.list(currentProfile?.id ?? '', typeof args.query === 'string' ? args.query : '');
      case 'login.reveal': {
        const r = await passwords.reveal(currentProfile?.id ?? '', getId(args.id), false);
        return r.password;
      }
      case 'login.save': {
        const res = await passwords.save(currentProfile?.id ?? '', {
          id: args.id,
          origin: String(args.origin ?? ''),
          username: String(args.username ?? ''),
          password: String(args.password ?? ''),
        });
        ctx.emit();
        return res;
      }
      case 'login.neverSave': {
        const res = await passwords.neverSave(currentProfile?.id ?? '', String(args.origin ?? ''));
        ctx.emit();
        return res;
      }
      case 'login.remove': {
        const res = await passwords.remove(currentProfile?.id ?? '', getId(args.id));
        ctx.emit();
        return res;
      }
      case 'login.prompt.close':
        overlays.setPasswordPromptOpen(false);
        return true;
      case 'browser.clearData': {
        const range = String(args.range ?? 'all');
        const partition = ctx.activePartition();
        const nowTs = Date.now();
        const offsets: Record<string, number> = { hour: 3600e3, day: 86400e3, week: 7 * 86400e3, month: 28 * 86400e3, all: nowTs };
        const since = range === 'all' ? 0 : Math.max(0, nowTs - (offsets[range] ?? nowTs));
        if (currentProfile) {
          await repository.call('clearBrowserData', {
            profileId: currentProfile.id,
            since,
            history: !!args.history,
            searchHistory: !!args.searchHistory,
            passwords: !!args.passwords,
          });
        }
        const sess = session.fromPartition(partition);
        if (args.cache) await sess.clearCache();
        if (args.cookies) await sess.clearStorageData();
        ctx.emit();
        return true;
      }
      case 'context.close':
        overlays.setContextMenuOpen(false);
        return true;
      case 'context.action': {
        const cmenu = overlays.contextMenuState;
        const actionId = typeof args.id === 'string' ? args.id : '';
        overlays.setContextMenuOpen(false);
        if (!cmenu || !actionId) return false;
        const tab = tabs.items.find((t) => t.id === cmenu.tabId);
        if (!tab || tab.view.webContents.isDestroyed()) return false;
        const wc = tab.view.webContents;
        switch (actionId) {
          case 'open-link-tab':
            if (cmenu.linkHref) tabs.create(cmenu.linkHref, { afterId: cmenu.tabId });
            return true;
          case 'copy-link':
            if (cmenu.linkHref) clipboard.writeText(cmenu.linkHref);
            return true;
          case 'copy-image':
            wc.copyImageAt(cmenu.x, cmenu.y);
            return true;
          case 'copy-image-url':
            if (cmenu.srcURL) clipboard.writeText(cmenu.srcURL);
            return true;
          case 'copy':
            wc.copy();
            return true;
          case 'cut':
            wc.cut();
            return true;
          case 'paste':
            wc.paste();
            return true;
          case 'search-selection':
            if (cmenu.selected) tabs.create(searchURL(cmenu.selected), { afterId: cmenu.tabId });
            return true;
          case 'back':
            if (wc.navigationHistory.canGoBack()) wc.navigationHistory.goBack();
            return true;
          case 'forward':
            if (wc.navigationHistory.canGoForward()) wc.navigationHistory.goForward();
            return true;
          case 'reload':
            if (tab.url) void tabs.reload(cmenu.tabId);
            return true;
          case 'inspect':
            wc.inspectElement(cmenu.x, cmenu.y);
            return true;
          case 'ask-ai': {
            ctx.prepareModal();
            if (tabs.active !== cmenu.tabId) tabs.select(cmenu.tabId);
            if (!aiFloatWin || aiFloatWin.isDestroyed()) {
              if (!tabs.side) tabs.side = true;
              tabs.layout();
              ctx.emit();
              if (!win.isDestroyed()) win.webContents.focus();
            } else {
              aiFloatWin.show();
              aiFloatWin.focus();
            }
            const promptText = cmenu.selected ? `关于以下内容：\n> ${cmenu.selected}\n\n请帮我` : '';
            ctx.emit({ type: 'ask-ai', tabId: cmenu.tabId, text: promptText });
            return true;
          }
          default:
            return false;
        }
      }
      case 'browser.menu': {
        if (!args.open) {
          overlays.setBrowserMenuOpen(false);
          return false;
        }
        overlays.setDownloadsOpen(false);
        overlays.setOmniboxOpen(false);
        overlays.setBookmarkOpen(false);
        const active = tabs.items.find((t) => t.id === tabs.active);
        const hasPage = !!active?.url && !isInternalUrl(active.url);
        const zoom = hasPage && !active.view.webContents.isDestroyed() ? Math.round((active.view.webContents.getZoomFactor?.() ?? 1) * 100) : 100;
        if (!overlays.browserMenuView.webContents.isDestroyed()) {
          overlays.browserMenuView.webContents.send('app:event', { type: 'menu-data', zoom, hasPage });
        }
        overlays.setBrowserMenuOpen(true, args.anchorRight);
        return true;
      }
      case 'omnibox.hold':
        overlays.omniboxHold = !!args.hold;
        return overlays.omniboxHold;
      case 'omnibox.open': {
        if (!args.open) {
          if (!overlays.omniboxHold) overlays.setOmniboxOpen(false);
          return;
        }
        const query = typeof args.query === 'string' ? args.query : '';
        if (Number.isFinite(args.x) && Number.isFinite(args.y) && Number.isFinite(args.width)) {
          overlays.omniboxBounds = { x: Number(args.x) - 20, y: Number(args.y) - 6, width: Number(args.width) + 40, height: Number(args.height) || 320 };
        }
        await overlays.refreshOmnibox(query);
        return;
      }
      case 'omnibox.remove': {
        if (currentProfile && typeof args.id === 'string' && args.id && args.id.length <= 100) {
          const removeMethod = args.kind === 'search' ? 'searchHistoryRemove' : 'historyRemove';
          await repository.call(removeMethod, { id: args.id, profileId: currentProfile.id });
          await overlays.refreshOmnibox(overlays.lastOmniboxQuery);
        }
        return true;
      }
      case 'omnibox.nav':
        if (overlays.omniboxOpen && !overlays.omniboxView.webContents.isDestroyed()) {
          overlays.omniboxView.webContents.send('app:event', { type: 'omnibox-nav', key: String(args.key ?? '') });
        }
        return;
      case 'omnibox.preview':
        if (typeof args.url === 'string' && !win.isDestroyed()) win.webContents.send('app:event', { type: 'omnibox-preview', url: args.url });
        return;
      case 'omnibox.close':
        overlays.setOmniboxOpen(false);
        return;
      case 'omnibox.pick': {
        overlays.setOmniboxOpen(false);
        if (typeof args.tabId === 'string' && tabs.items.some((t) => t.id === args.tabId)) tabs.select(args.tabId);
        else if (typeof args.url === 'string') await tabs.navigate(tabs.active, args.url);
        return;
      }
      case 'navigation.menu': {
        const active = tabs.items.find((t) => t.id === tabs.active);
        const canReload = !!active?.url && !isInternalUrl(active.url);
        Menu.buildFromTemplate([
          { label: '正常加载', enabled: canReload, click: () => { if (active) tabs.reload(active.id); } },
          { label: '清除缓存加载', enabled: canReload, click: () => { if (active) void tabs.reloadClearCache(active.id); } },
        ]).popup({ window: win });
        return;
      }
      case 'side': {
        if (args.open && !tabs.side) ctx.prepareModal();
        tabs.side = !!args.open;
        tabs.layout();
        if (overlays.findOverlayOpen) overlays.positionFind();
        ctx.emit();
        return;
      }
      case 'side.resize.start':
        return overlays.startSideDrag(args.startScreenX);
      case 'side.resize': {
        if (!Number.isFinite(args.width)) return tabs.sideWidth;
        const [w] = win.getContentSize();
        tabs.sideWidth = clampSideWidth(Number(args.width), w);
        tabs.layout();
        if (overlays.findOverlayOpen) overlays.positionFind();
        const effective = tabs.effectiveSideWidth(w) || tabs.sideWidth;
        if (!win.webContents.isDestroyed()) win.webContents.send('app:event', { type: 'side-width', width: effective });
        if (args.commit) ctx.emit();
        return effective;
      }
      case 'side.resize.end':
        overlays.stopSideDrag(Number(args.width), !args.cancel);
        return tabs.sideWidth;
      case 'ai.float': {
        if (args.open) {
          ctx.prepareModal();
          tabs.side = false;
          tabs.layout();
          let floatWin = ctx.getAiFloatWin();
          if (!floatWin || floatWin.isDestroyed()) {
            const bounds = ctx.getAiFloatBounds();
            floatWin = new BrowserWindow({
              width: bounds.width,
              height: bounds.height,
              minWidth: 340,
              minHeight: 460,
              frame: false,
              alwaysOnTop: ctx.getAiFloatPinned(),
              backgroundColor: '#fcfdfd',
              webPreferences: { preload: ctx.panelPreloadPath, contextIsolation: true, nodeIntegration: false, sandbox: true },
            });
            ctx.setAiFloatWin(floatWin);
            floatWin.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
            floatWin.webContents.on('will-navigate', (e) => e.preventDefault());
            floatWin.on('resize', () => {
              const fwRef = ctx.getAiFloatWin();
              if (fwRef && !fwRef.isDestroyed()) {
                const [fw, fh] = fwRef.getSize();
                ctx.setAiFloatBounds({ width: fw, height: fh });
              }
            });
            floatWin.on('closed', () => {
              ctx.setAiFloatWin(undefined);
              ctx.emit();
            });
            await floatWin.loadFile(path.join(ctx.uiDir, 'index.html'), { query: { mode: 'ai-float' } });
            void floatWin.webContents.setVisualZoomLevelLimits(1, 1).catch(() => {});
          } else {
            floatWin.setAlwaysOnTop(ctx.getAiFloatPinned());
            floatWin.show();
            floatWin.focus();
          }
        } else {
          if (aiFloatWin && !aiFloatWin.isDestroyed()) aiFloatWin.close();
          if (args.dock) {
            ctx.prepareModal();
            tabs.side = true;
            tabs.layout();
            if (!win.isDestroyed()) {
              if (win.isMinimized()) win.restore();
              win.show();
              win.focus();
            }
          }
        }
        ctx.emit();
        return;
      }
      case 'ai.float.pin': {
        const pinned = !!args.pinned;
        ctx.setAiFloatPinned(pinned);
        const floatWin = ctx.getAiFloatWin();
        if (floatWin && !floatWin.isDestroyed()) floatWin.setAlwaysOnTop(pinned);
        ctx.emit();
        return pinned;
      }
      case 'settings': {
        overlays.setBrowserMenuOpen(false);
        overlays.setBookmarkOpen(false);
        overlays.setFindOverlayOpen(false);
        if (args.open) {
          const sec = typeof args.section === 'string' ? args.section : '';
          const target = sec === 'history' ? 'dv://history' : sec === 'bookmarks' ? 'dv://bookmarks' : sec === 'passwords' ? 'dv://passwords' : sec ? `dv://settings/${sec}` : 'dv://settings';
          tabs.openInternal(target);
          if (!win.isDestroyed()) {
            if (win.isMinimized()) win.restore();
            win.show();
            win.focus();
          }
        } else {
          const active = tabs.items.find((t) => t.id === tabs.active);
          if (active && isInternalUrl(active.url)) tabs.close(active.id);
        }
        return;
      }
      case 'window':
        if (args.action === 'minimize') win.minimize();
        if (args.action === 'maximize') win.isMaximized() ? win.unmaximize() : win.maximize();
        if (args.action === 'close') win.close();
        return;
      case 'backend.restart':
        await service.stop();
        await service.start();
        ctx.emit();
        return;
      case 'permission':
        return host.answer(getId(args.id), String(args.choice));
      case 'approval.mode': {
        const mode = args.mode;
        if (mode !== 'approval' && mode !== 'full_access') throw new Error('无效权限模式');
        await repository.editConfig((data) => {
          data.settings.approvalMode = mode;
        });
        if (mode === 'full_access') host.grantPending();
        ctx.emit();
        return mode;
      }
      case 'chat.stop': {
        const targetTabId = typeof args.tabId === 'string' ? args.tabId : tabs.active;
        const targetRun = typeof args.runId === 'string' ? host.activeRuns.find((a) => a.runId === args.runId) : host.activeRuns.find((a) => a.target.tabId === targetTabId);
        if (targetRun) host.cancel(targetRun.runId);
        return service.request('chat.stop', targetRun ? { runId: targetRun.runId } : { tabId: targetTabId });
      }
      case 'download.cancel':
        return downloads.cancel(getId(args.id));
      case 'download.open':
        return downloads.open(getId(args.id));
      case 'download.reveal':
        return downloads.reveal(getId(args.id));
      case 'download.clear':
        return downloads.clear();
      case 'downloads.toggle':
        return overlays.setDownloadsOpen(args.open === undefined ? !overlays.downloadsOpen : !!args.open, args.anchorRight);
      case 'downloads.resize':
        if (Number.isFinite(args.height)) {
          overlays.downloadsHeight = Math.max(72, Math.min(390, Number(args.height)));
          if (overlays.downloadsOpen) overlays.positionDownloads();
        }
        return;
    }
    if (method === 'chat.send' || method === 'run.start') {
      if (!tabs.side && !aiFloatWin) ctx.prepareModal();
      const tab = tabs.get(typeof args.tabId === 'string' && args.tabId ? args.tabId : undefined);
      const isHttp = /^https?:/.test(tab.url);
      let sourceOrigin = '';
      if (isHttp) {
        try {
          sourceOrigin = new URL(tab.url).origin;
        } catch {}
      }
      const sourceMeta = isHttp ? { sourceUrl: tab.url, sourceTitle: tab.title, sourceOrigin } : {};
      let chatId = typeof args.chatId === 'string' && args.chatId ? args.chatId : tab.chatId || '';
      if (!chatId) {
        chatId = await service.request('chat.new', sourceMeta);
      }
      if (tab.chatId !== chatId) {
        tab.chatId = chatId;
        tabs.persist();
      }
      const sharedTabIds = Array.isArray(args.sharedTabIds)
        ? args.sharedTabIds.filter((id: unknown): id is string => typeof id === 'string' && Boolean(id.trim()))
        : [];
      const tabContext = buildTabContext(tabs.state(), tab.id, sharedTabIds);
      const outcome = await service.request(method, { ...args, chatId, tabId: tab.id, tabUrl: tab.url, tabContext, ...sourceMeta });
      return outcome && typeof outcome === 'object' ? { ...outcome, chatId } : outcome;
    }
    if (method === 'filesystem.choose') {
      if (service.busy) throw new Error('请先停止任务');
      const config = repository.publicSettings().mcp.find((c) => c.id === FILESYSTEM_ID)!;
      const picked = await dialog.showOpenDialog(win, { title: '选择 AI 文件工作目录', defaultPath: config.directory, properties: ['openDirectory'] });
      if (picked.canceled) return false;
      const latest = repository.publicSettings().mcp.find((c) => c.id === FILESYSTEM_ID)!;
      await service.request('mcp.save', { value: { ...latest, directory: picked.filePaths[0] } });
      return true;
    }
    if (method === 'filesystem.open') {
      const config = repository.publicSettings().mcp.find((c) => c.id === FILESYSTEM_ID)!;
      const error = await shell.openPath(await filesystemDirectory(config.directory));
      if (error) throw new Error('无法打开工作目录');
      return true;
    }
    if (method === 'skill.openDirectory') {
      const directory = await service.request('skill.directory', args);
      const error = await shell.openPath(directory);
      if (error) throw new Error(error);
      return true;
    }
    if (method === 'skill.import') {
      const picked = await dialog.showOpenDialog(win, { title: '选择包含 SKILL.md 的技能目录', properties: ['openDirectory'] });
      if (picked.canceled) return;
      return service.request('skill.import', { directory: picked.filePaths[0] });
    }
    if (method === 'image.preview.open') {
      const result = await service.request('image.preview', { ...args, fullSize: true });
      if (!overlays.imagePreviewView.webContents.isDestroyed()) {
        overlays.imagePreviewView.webContents.send('app:event', { type: 'image-preview', url: result.url, name: result.meta?.name });
      }
      overlays.setImagePreviewOpen(true);
      return true;
    }
    if (method === 'image.preview.close') {
      overlays.setImagePreviewOpen(false);
      return true;
    }
    if (method === 'image.stage' || method === 'image.preview') return service.request(method, args);
    if (method === 'chat.new') {
      const id = await service.request(method, args, 30000);
      const tab = tabs.items.find((t) => t.id === (typeof args.tabId === 'string' ? args.tabId : tabs.active));
      if (tab) {
        tab.chatId = id;
        tabs.persist();
        ctx.emit();
      }
      return id;
    }
    if (method === 'chat.select') {
      const res = await service.request(method, args, 30000);
      const tab = tabs.items.find((t) => t.id === (typeof args.tabId === 'string' ? args.tabId : tabs.active));
      if (tab && typeof args.id === 'string') {
        tab.chatId = args.id;
        tabs.persist();
        ctx.emit();
      }
      return res;
    }
    if (method === 'chat.remove' || method === 'chat.removeMany') {
      if (ctx.getProfileChanging() || !currentProfile) throw new Error('当前身份不可用，请重新确认');
      const single = method === 'chat.remove';
      const removedIds = new Set(await service.deleteChats(args, single));
      let touched = false;
      for (const tab of tabs.items) {
        if (tab.chatId && removedIds.has(tab.chatId)) {
          tab.chatId = '';
          touched = true;
        }
      }
      if (touched) {
        tabs.persist();
        ctx.emit();
      }
      return single ? true : removedIds.size;
    }
    if (method === 'run.plan.confirm') {
      const runId = getId(args.runId);
      if (typeof args.approved !== 'boolean') throw new Error('无效确认参数');
      const revKey = Number.isInteger(args.revision) ? String(args.revision) : 'current';
      const lockKey = `${runId}:${revKey}`;
      const previous = planConfirmQueues.get(lockKey) ?? Promise.resolve();
      const current = previous
        .catch(() => {})
        .then(async () => {
          const run = await repository.run(runId);
          const plan = run?.plan;
          if (!plan) throw new Error('当前没有待确认的计划');
          if (plan.revision !== undefined && args.revision !== plan.revision) {
            throw new Error('计划已变化，请重新确认');
          }
          const isResearch = Array.isArray(plan.researchOrigins) && plan.researchOrigins.length > 0;
          try {
            const outcome = await service.request(method, { ...args, runId, revision: args.revision ?? plan.revision }, 30000);
            if (args.approved === true && isResearch) {
              host.setResearchLock(runId, false);
              host.setResearchScope(runId, plan.researchOrigins, plan.researchUrls);
            } else if (args.approved === false) {
              host.setResearchScope(runId, undefined);
              if (isResearch) host.setResearchLock(runId, true);
            }
            return outcome;
          } catch (error) {
            const code = (error as { code?: string } | null)?.code;
            if (code !== 'PLAN_CONFLICT' && code !== 'STALE_PLAN_REVISION' && code !== 'INVALID_STATE') {
              host.setResearchScope(runId, undefined);
              if (isResearch) {
                host.setResearchLock(runId, true);
                host.cancel(runId);
                void service.request('chat.stop', { runId }).catch(() => {});
              }
            }
            throw error;
          }
        })
        .finally(() => {
          if (planConfirmQueues.get(lockKey) === current) planConfirmQueues.delete(lockKey);
        });
      planConfirmQueues.set(lockKey, current);
      return current;
    }
    if (method === 'artifact.revision') return service.request(method, args);
    if (aiMethods.has(method)) return service.request(method, args, method === 'mcp.test' ? 45000 : 30000);
    throw new Error('未知应用操作');
  });
}
