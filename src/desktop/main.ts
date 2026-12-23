import { HistoryConfirmation } from './history-confirmation.js';
import { app, BrowserWindow, session, dialog, safeStorage, shell, protocol, net } from 'electron';
import { ChatImages } from './chat-images.js';
import { ToolResults } from './tool-results.js';
import { ArtifactsStore } from './artifacts.js';
import { ResourceService } from './resource-service.js';
import { PREVIEW_MAX_BYTES, readBoundedUtf8, renderCsvPreviewHTML, renderMarkdownPreviewHTML } from './artifact-preview.js';
import { pathToFileURL } from 'node:url';
import { decodeChatImage } from './image-codec.js';
import path from 'node:path';
import { mkdirSync, existsSync, readFileSync } from 'node:fs';
import { copyFile, writeFile } from 'node:fs/promises';
import { Repository } from './repository.js';
import { DesktopApplication } from './application.js';
import { Tabs, isInternalUrl } from './tabs.js';
import { CertificatePolicy } from './certificate-policy.js';
import { createIncognitoWindow } from './incognito-window.js';
import { PasswordManager } from './password-manager.js';
import { configureSearchEngine, currentSearchEngine } from './search-url.js';
import { readAiServicePrefs, syncModalRuntime, syncSearchProviderRuntime } from './ipc-router.js';
import { TabStore } from './tab-store.js';
import { BackendBridge } from './backend.js';
import { DesktopHost } from './host.js';
import { BrowserMcpHost } from './browser-mcp-host.js';
import { createWorkspaceSandbox, takeModalCredentials } from './workspace-exec.js';
import { buildUnifiedBrowserCatalog } from './browser-tools.js';
import { dataDirectory } from './profile.js';
import { attachDevelopment } from './development.js';
import { DownloadManager } from './downloads.js';
import { initializeFilesystem } from './filesystem.js';
import { initializePackageServices, packageRuntime } from './builtin-packages.js';
import { filesystemRuntime } from './filesystem.js';
import { OverlayManager } from './overlay-manager.js';
import { registerMainIpcHandlers } from './ipc-router.js';

const root = app.isPackaged ? app.getAppPath() : path.resolve(__dirname, '../..');
const envPath = path.join(app.isPackaged ? path.dirname(app.getPath('exe')) : root, '.env');
const modalEnv = new Map<string, string>();
if (existsSync(envPath)) {
  for (const raw of readFileSync(envPath, 'utf8').split(/\r?\n/)) {
    const line = raw.trim();
    if (!line || line.startsWith('#')) continue;
    const eq = line.indexOf('=');
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    let val = line.slice(eq + 1).trim();
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) val = val.slice(1, -1);
    if (/^MODAL_TOKEN_(?:ID|SECRET)$/i.test(key)) {
      if (!modalEnv.has(key.toUpperCase())) modalEnv.set(key.toUpperCase(), val);
      continue;
    }
    if (key && !(key in process.env)) process.env[key] = val;
  }
}
const modalCredentials = takeModalCredentials(process.env, modalEnv);
modalEnv.clear();
const development = !app.isPackaged && process.env.DV_AGENT_DEV === '1' && !!process.send;
let dev: Awaited<ReturnType<typeof attachDevelopment>> | undefined;
const profile = process.env.DV_AGENT_DATA_DIR
  ? path.resolve(process.env.DV_AGENT_DATA_DIR)
  : dataDirectory(root, app.getPath('exe'), app.isPackaged);
mkdirSync(profile, { recursive: true });
app.setPath('userData', profile);
app.setPath('sessionData', profile);
app.setAppLogsPath(path.join(profile, 'logs'));
app.setPath('crashDumps', path.join(profile, 'crashes'));
protocol.registerSchemesAsPrivileged([{ scheme: 'artifact', privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true } }]);

let win: BrowserWindow;
let tabs: Tabs;
let tabStore: TabStore;
let backend: BackendBridge;
let host: DesktopHost;
let browserMcpHost: BrowserMcpHost | undefined;
let service: DesktopApplication;
let repository: Repository;
let quitting = false;
const certificatePolicy = new CertificatePolicy();

app.on('certificate-error', (event, webContents, url, error, certificate, callback) => {
  const decision = certificatePolicy.handleCertificateError(webContents, url, error, certificate);
  if (decision.allow) {
    event.preventDefault();
    callback(true);
    return;
  }
  callback(false);
});
if (!app.requestSingleInstanceLock()) {
  if (development) process.send?.({ type: 'dev:blocked' });
  app.exit(0);
}
app.on('second-instance', () => {
  if (win && !win.isDestroyed()) {
    if (win.isMinimized()) win.restore();
    win.show();
    win.focus();
  }
});

app
  .whenReady()
  .then(async () => {
    const mcpResources = app.isPackaged ? path.join(process.resourcesPath, 'mcp') : path.join(root, 'dist/mcp');
    const skillResources = app.isPackaged ? path.join(process.resourcesPath, 'skills', 'builtin') : path.join(root, 'dist/defaults/skills');
    const uiDir = path.join(__dirname, '../ui');
    const panelPreloadPath = path.join(__dirname, 'panel-preload.js');

    repository = new Repository(
      profile,
      {
        encrypt: async (value) => {
          try {
            if (!(await safeStorage.isAsyncEncryptionAvailable())) throw new Error();
            return (await safeStorage.encryptStringAsync(value)).toString('base64');
          } catch {
            throw new Error('本地凭据无法加密；原文件已保留');
          }
        },
        decrypt: async (value) => {
          try {
            if (!(await safeStorage.isAsyncEncryptionAvailable())) throw new Error();
            return (await safeStorage.decryptStringAsync(Buffer.from(value, 'base64'))).result;
          } catch {
            throw new Error('本地凭据无法解密，请重新填写对应凭据；原文件已保留');
          }
        },
      },
      (config) => packageRuntime(filesystemRuntime(config, process.execPath, path.join(mcpResources, 'filesystem')), process.execPath, skillResources),
      path.join(__dirname, '../defaults/models.json'),
      true,
    );
    await repository.load();

    const images = new ChatImages(path.join(profile, 'chat-images'), (bytes) => decodeChatImage(win.webContents, bytes));
    const toolResults = new ToolResults(path.join(profile, 'tool-results'));
    const artifacts = new ArtifactsStore(path.join(profile, 'artifacts'));
    const resources = new ResourceService(path.join(profile, 'resources'), repository, { toolResults, artifacts, images });
    await resources.recoverOrphans();
    const passwords = new PasswordManager(repository);

    const configuredPartitions = new Set<string>();
    const ensurePartition = (partitionName: string) => {
      if (!partitionName || configuredPartitions.has(partitionName)) return;
      configuredPartitions.add(partitionName);
      const sess = session.fromPartition(partitionName);
      sess.setPermissionRequestHandler((_wc, _permission, callback) => callback(false));
      sess.protocol.handle('artifact', async (request) => {
        try {
          const reqUrl = new URL(request.url);
          const { filePath, mimeType } = await artifacts.resolvePreviewUrl(request.url);
          const ext = path.extname(filePath).toLowerCase();
          if (reqUrl.searchParams.get('preview') === '1' && (ext === '.csv' || ext === '.tsv' || ext === '.md')) {
            const { text: raw, truncated } = await readBoundedUtf8(filePath, PREVIEW_MAX_BYTES);
            const html =
              ext === '.md'
                ? renderMarkdownPreviewHTML(path.basename(filePath), raw, truncated)
                : renderCsvPreviewHTML(path.basename(filePath), raw, ext === '.tsv' ? '\t' : ',', { truncatedByBytes: truncated });
            return new Response(html, { status: 200, headers: { 'content-type': 'text/html; charset=utf-8' } });
          }
          const res = await net.fetch(pathToFileURL(filePath).href);
          const headers = new Headers(res.headers);
          headers.set('content-type', mimeType);
          return new Response(res.body, { status: res.status, headers });
        } catch (error: any) {
          return new Response(String(error?.message || 'Artifact not found'), { status: 404, headers: { 'content-type': 'text/plain; charset=utf-8' } });
        }
      });
      if (downloads) downloads.attach(sess);
    };

    let profiles: any[] = await repository.call('profileList').catch(() => []);
    let currentProfile: any = await repository.call('activeProfile').catch(() => null);
    if (!currentProfile && profiles.length) {
      currentProfile = await repository.call('profileSelect', { id: profiles[0].id }).catch(() => profiles[0]);
    }
    let needsProfileOnboarding = profiles.length === 0;
    const activePartition = () => currentProfile?.partitionName || 'persist:browser';
    const prefs = await repository.call('browserPrefs').catch(() => ({
      searchEngine: 'bing',
      customSearchUrl: '',
      passwordSavePrompt: true,
      passwordAutoFill: true,
      downloadDir: '',
      downloadAskSave: false,
    }));
    configureSearchEngine(prefs?.searchEngine || 'bing', prefs?.customSearchUrl || '');
    await syncSearchProviderRuntime(repository);
    const hasEnvModalCredentials = !!(modalCredentials.tokenId && modalCredentials.tokenSecret);
    const buildAiPrefs = async () => ({
      ...await readAiServicePrefs(repository),
      hasEnvModalCredentials,
    });
    let aiPrefs = await buildAiPrefs();
    const syncAiPrefs = async () => {
      aiPrefs = await buildAiPrefs();
      return aiPrefs;
    };
    const autofillAndDownloadPrefs = {
      passwordSavePrompt: prefs?.passwordSavePrompt !== false,
      passwordAutoFill: prefs?.passwordAutoFill !== false,
      downloadDir: typeof prefs?.downloadDir === 'string' ? prefs.downloadDir : '',
      downloadAskSave: !!prefs?.downloadAskSave,
    };
    const activeDownloadDir = () => autofillAndDownloadPrefs.downloadDir || app.getPath('downloads');

    await initializeFilesystem(repository);
    await initializePackageServices(repository);
    repository.onFailure = (error) => {
      host?.reset();
      void backend?.stop().catch(() => {});
      dialog.showErrorBox('Storage unavailable', error.message);
    };
    tabStore = new TabStore(repository);
    if (!needsProfileOnboarding && currentProfile) await tabStore.load(currentProfile.id);

    win = new BrowserWindow({
      width: 1440,
      height: 960,
      minWidth: 980,
      minHeight: 640,
      show: process.env.DV_AGENT_SMOKE !== '1',
      frame: false,
      backgroundColor: '#ffffff',
      webPreferences: { preload: panelPreloadPath, contextIsolation: true, nodeIntegration: false, sandbox: true },
    });

    const historyConfirmation = new HistoryConfirmation(win, panelPreloadPath, path.join(uiDir, 'history-confirmation.html'));
    let aiFloatWin: BrowserWindow | undefined;
    let aiFloatPinned = true;
    let aiFloatBounds = { width: 480, height: 720 };

    const bookmarkedUrls = new Set<string>();
    const syncBookmarkedUrls = async () => {
      if (!currentProfile) {
        bookmarkedUrls.clear();
        return;
      }
      const res = await repository.call('bookmarkList', { profileId: currentProfile.id }).catch(() => ({ items: [] }));
      bookmarkedUrls.clear();
      for (const item of res?.items ?? []) if (typeof item.url === 'string') bookmarkedUrls.add(item.url);
    };
    await syncBookmarkedUrls();

    const emit = (event: any = { type: 'state' }) => {
      if (quitting || win.isDestroyed()) return;
      win.webContents.send('app:event', event);
      if (!overlays.downloadsView.webContents.isDestroyed()) overlays.downloadsView.webContents.send('app:event', event);
      if (aiFloatWin && !aiFloatWin.isDestroyed()) aiFloatWin.webContents.send('app:event', event);
    };

    const overlays = new OverlayManager({
      win,
      preloadPath: panelPreloadPath,
      uiDir,
      historyConfirmation,
      getTabs: () => tabs,
      getCurrentProfile: () => currentProfile,
      repository,
      emit,
    });

    const emitWindow = () => emit({ type: 'window-state', maximized: win.isMaximized() });
    win.on('maximize', emitWindow);
    win.on('unmaximize', emitWindow);
    win.on('restore', emitWindow);

    let profileChanging = false;
    async function changeProfile<T>(change: () => Promise<T>): Promise<T> {
      if (profileChanging) throw new Error('正在切换身份，请稍后重试');
      if (service.busy) throw new Error('请先停止正在执行的 AI 任务');
      const prevProfileId = currentProfile?.id ?? '';
      profileChanging = true;
      historyConfirmation.cancel();
      if (aiFloatWin && !aiFloatWin.isDestroyed()) aiFloatWin.webContents.send('app:event', { type: 'history-confirmation-cancel' });
      try {
        const result = await change();
        if ((currentProfile?.id ?? '') !== prevProfileId) {
          await browserMcpHost?.onProfileChanged(prevProfileId, currentProfile?.id ?? '');
        }
        return result;
      } finally {
        profileChanging = false;
      }
    }

    const incognitoHandlers = new Map<Electron.WebContents, (method: string, args: any, frame: Electron.WebFrameMain | null) => Promise<any>>();
    const openIncognitoWindow = () => {
      void createIncognitoWindow({
        repository,
        uiRoot: uiDir,
        preloadPath: panelPreloadPath,
        onNewIncognito: openIncognitoWindow,
        registerHandler: (wc, h) => incognitoHandlers.set(wc, h),
        unregisterHandler: (wc) => incognitoHandlers.delete(wc),
        certificatePolicy,
      }).catch(() => {});
    };

    tabs = new Tabs(
      win,
      tabStore,
      () => {
        tabs.layout();
        historyConfirmation.keepFocus();
        if (overlays.findOverlayOpen) overlays.positionFind();
        emit();
      },
      (id) => {
        passwords.clearPending(id);
        host?.forget(id);
        const run = host?.activeRuns.find((a) => a.target.tabId === id);
        if (run) {
          host.cancel(run.runId);
          void backend.request('chat.stop', { runId: run.runId }).catch(() => {});
        }
      },
      (error) => dialog.showErrorBox('Tab save failed', error.message),
      () => overlays.raiseAll(),
      () => overlays.closeTransientPopups(),
      (url, title, tabId) => {
        if (currentProfile) void repository.call('historyRecord', { profileId: currentProfile.id, url, title }).catch(() => {});
        if (tabId && currentProfile) {
          const pending = passwords.peekPending(tabId);
          if (pending && pending.profileId === currentProfile.id && url && url !== pending.submittedUrl) {
            passwords.takePending(tabId);
            void (async () => {
              const { items } = await passwords.candidates(currentProfile.id, pending.origin);
              const isUpdate = items.some((i: any) => i.username === pending.username);
              if (!overlays.passwordPromptView.webContents.isDestroyed()) {
                overlays.passwordPromptView.webContents.send('app:event', {
                  type: 'password-prompt-data',
                  origin: pending.origin,
                  username: pending.username,
                  password: pending.password,
                  isUpdate,
                });
              }
              overlays.setPasswordPromptOpen(true);
            })().catch(() => {});
          }
        }
      },
      (event) => {
        if (event.type === 'find-open') overlays.setFindOverlayOpen(true);
        else if (event.type === 'find-result' && !overlays.findView.webContents.isDestroyed()) {
          overlays.findView.webContents.send('app:event', event);
        }
      },
      (tabId, params) => overlays.openContextMenu(tabId, params),
      () => {
        const p = activePartition();
        ensurePartition(p);
        return p;
      },
      (query) => {
        if (currentProfile) void repository.call('searchHistoryRecord', { profileId: currentProfile.id, query, engineId: currentSearchEngine().engine }).catch(() => {});
      },
      openIncognitoWindow,
      certificatePolicy,
    );

    host = new DesktopHost(
      tabs,
      () => emit(),
      (runId, waiting) => {
        if (backend?.status === 'ready') void backend.request('run.permission', { runId, waiting }).catch(() => {});
      },
      (id) => !!repository.publicSettings().mcp.some((config: any) => config.id === id && config.enabled),
      { directory: () => activeDownloadDir(), save: (url, filename, signal) => downloads.savePng(url, filename, signal) },
      undefined,
      () => repository.publicSettings().approvalMode === 'full_access',
      images,
      toolResults,
      artifacts,
      createWorkspaceSandbox(process.env.DV_AGENT_SMOKE === '1' && process.env.DV_AGENT_TEST_MODAL !== '1' ? {} : modalCredentials, () => emit()),
      resources,
    );
    browserMcpHost = new BrowserMcpHost({
      tabs,
      outputDir: path.join(profile, 'playwright-mcp-output'),
      disconnectWhenIdle: true,
    });
    host.setBrowserProvider(browserMcpHost);
    const officialBrowserTools = await host.builtinMcp.listTools('playwright').catch(() => []);
    let unifiedBrowserTools = buildUnifiedBrowserCatalog(officialBrowserTools);
    let pendingBuiltinMcpSync = false;
    let latestOfficialBrowserTools = officialBrowserTools;
    const syncBuiltinBrowserTools = async (refreshedOfficialTools: any[]) => {
      latestOfficialBrowserTools = refreshedOfficialTools;
      unifiedBrowserTools = buildUnifiedBrowserCatalog(refreshedOfficialTools);
      backend?.updateTools(unifiedBrowserTools);
      if (backend?.status === 'ready') {
        try {
          const syncRes = await backend.request('builtinMcp.sync', { browserTools: unifiedBrowserTools });
          const syncedCount = typeof syncRes?.count === 'number' ? syncRes.count : -1;
          if (syncedCount !== unifiedBrowserTools.length) {
            throw new Error(`工具目录同步数量不一致 (expected ${unifiedBrowserTools.length}, got ${syncedCount})`);
          }
          pendingBuiltinMcpSync = false;
          host.builtinMcp.markSynced('playwright', refreshedOfficialTools.length);
        } catch (error) {
          pendingBuiltinMcpSync = true;
          host.builtinMcp.markSyncFailed('playwright', error);
        }
      } else {
        pendingBuiltinMcpSync = true;
      }
      emit();
    };
    host.builtinMcp.onToolsUpdated(async (id, tools) => {
      if (id === 'playwright') {
        await syncBuiltinBrowserTools(tools);
      }
    });
    await syncModalRuntime(repository, host, modalCredentials);
    const prepareModal = () => {
      if (!aiPrefs.modalEnabled) return;
      void host.sandbox.initialize().catch(() => {});
    };
    tabs.selectionChanged = () => {
      if (tabs.side) prepareModal();
      if (overlays.findOverlayOpen) overlays.setFindOverlayOpen(false);
      if (overlays.contextMenuOpen) overlays.setContextMenuOpen(false);
      emit();
    };

    backend = new BackendBridge({
      root,
      profile,
      packaged: app.isPackaged,
      resources: process.resourcesPath,
      tools: unifiedBrowserTools,
      config: () => repository.runtimeConfig(),
      event: (event) => {
        void service.event(event).catch(() => {});
        emit(event);
      },
      changed: () => {
        if (backend.status === 'ready') {
          if (pendingBuiltinMcpSync) {
            void syncBuiltinBrowserTools(latestOfficialBrowserTools);
          } else {
            host.builtinMcp.markSynced('playwright', latestOfficialBrowserTools.length);
          }
        }
        if (backend.status === 'failed') {
          host.reset();
          if (service) void service.interrupted().catch((error) => dialog.showErrorBox('数据保存失败', error.message));
        }
        emit();
      },
      host: async (method, args) => {
        if (method.startsWith('credential.') || method === 'run.checkpoint') return service.host(method, args);
        const result = await host.execute(method, args);
        if (method === 'run.end') await service.host(method, args);
        return result;
      },
    });

    service = new DesktopApplication(
      repository,
      backend,
      () => emit(),
      () => host.reset(),
      (id) => host.revokeMcp(id),
      skillResources,
      images,
      toolResults,
      (runId) => host.finish(runId),
      artifacts,
      async (file) => {
        const error = await shell.openPath(path.normalize(file));
        if (error) throw new Error(`无法用系统默认应用打开该文件：${error}`);
        return '';
      },
      (file) => shell.showItemInFolder(path.normalize(file)),
      async (file, bytes) => {
        const choice = await dialog.showSaveDialog(win, { title: '保存文件副本', defaultPath: path.basename(file) });
        if (choice.canceled || !choice.filePath) return false;
        if(bytes)await writeFile(choice.filePath,bytes);
        else await copyFile(file, choice.filePath);
        return true;
      },
      true,
      resources,
    );
    service.setProfileContext(currentProfile?.id ?? '');

    const buildBuiltinToolsSnapshot = () => [
      ...unifiedBrowserTools.map((t) => ({
        name: t.function.name,
        description: t.function.description,
        sourceType: (t as any).mcpSource === 'official_playwright_mcp' ? 'mcp' : 'builtin',
        sourceLabel:
          t.function.name === 'readImage'
            ? '内置 · 图片'
            : (t as any).mcpSource === 'official_playwright_mcp'
              ? '官方 · Playwright MCP'
              : '内置 · 浏览器',
      })),
      { name: 'skill_read', description: '按需读取已启用技能的 SKILL.md 或目录内文本资源', sourceType: 'builtin', sourceLabel: '内置 · 技能' },
      { name: 'tool_result_read', description: '按句柄分段读取或按关键词检索已外存的大型工具返回结果', sourceType: 'builtin', sourceLabel: '内置 · 任务' },
      { name: 'task_state_update', description: '完整替换本轮模型任务笔记，结论仍需工具验证', sourceType: 'builtin', sourceLabel: '内置 · 任务' },
      { name: 'artifact_write', description: '将 HTML、CSS、Markdown、JSON 等交付产物写入受控会话产物目录并返回 artifact:// 预览地址', sourceType: 'builtin', sourceLabel: '内置 · 产物' },
      { name: 'artifact_edit', description: '对当前会话产物目录中已有的文本产物执行局部精确替换（避免全量重写或脚本修补）', sourceType: 'builtin', sourceLabel: '内置 · 产物' },
      { name: 'artifact_read', description: '分段读取当前会话产物目录中的文本产物内容', sourceType: 'builtin', sourceLabel: '内置 · 产物' },
      { name: 'artifact_list', description: '列出当前会话产物目录中已生成的所有交付文件', sourceType: 'builtin', sourceLabel: '内置 · 产物' },
      { name: 'doc_read', description: '结构化读取 PDF、Word(.docx)、Excel(.xlsx) 或 PPT(.pptx) 文档内容', sourceType: 'builtin', sourceLabel: '内置 · 文档' },
      { name: 'doc_write', description: '生成结构化 Word(.docx)、Excel(.xlsx)、PPT(.pptx) 或 PDF(.pdf) 文档并写入受控产物目录', sourceType: 'builtin', sourceLabel: '内置 · 文档' },
      { name: 'workspace_exec', description: '在 Modal 沙箱运行 Python 分析。用户确认后发送本次代码和选中的输入文件，并返回声明的产物。', sourceType: 'builtin', sourceLabel: '内置 · 执行' },
    ];

    const snapshot = async () => {
      const [state, activeRuns] = await Promise.all([service.snapshot(), service.activeRunsSnapshot()]);
      const hostMap = new Map(host.activeRuns.map((a) => [a.runId, a]));
      const runs = activeRuns.map((r: any) => {
        const h = hostMap.get(r.runId);
        return h ? { ...r, chatId: h.chatId, tabId: h.target.tabId, browserVisibleActive: Boolean(h.browserVisibleActive) } : r;
      });
      const activeTab = tabs.items.find((t) => t.id === tabs.active);
      const activeChatId = activeTab?.chatId || undefined;
      const running = runs.find((r: any) => (activeChatId && r.chatId === activeChatId) || r.tabId === tabs.active) ?? null;
      const perm = host.permissionFor(tabs.active, activeChatId);
      const settingsOpen = !!activeTab && isInternalUrl(activeTab.url);
      return {
        ...state,
        ...(development ? { development: true } : {}),
        window: { maximized: win.isMaximized() },
        tabs: tabs.state().map((tab) => ({ ...tab, ownerRunId: host.ownerOf(tab.id)?.runId })),
        active: tabs.active,
        activeTabChatId: activeTab?.chatId ?? '',
        side: tabs.side,
        sideWidth: tabs.sideWidth,
        settingsOpen,
        findOpen: tabs.findOpen,
        bookmarked: !!activeTab?.url && !settingsOpen && bookmarkedUrls.has(activeTab.url),
        running,
        runs,
        builtinTools: buildBuiltinToolsSnapshot(),
        builtinMcp: host.builtinMcp.statusSnapshot(),
        aiFloating: !!aiFloatWin && !aiFloatWin.isDestroyed(),
        aiFloatPinned,
        sandboxPreparation: host.sandbox.preparationStatus,
        downloads: downloads.list(),
        downloadsOpen: overlays.downloadsOpen,
        permission: perm ? { id: perm.id, runId: perm.runId, tabId: perm.tabId, chatId: perm.chatId, scope: perm.scope, detail: perm.detail } : null,
        pendingPermissions: host.pendingPermissions(),
        profile: currentProfile,
        profiles,
        incognito: false,
        needsProfileOnboarding,
        browserPrefs: { ...currentSearchEngine(), ...autofillAndDownloadPrefs, ...aiPrefs, defaultDownloadDir: app.getPath('downloads') },
        backend: { status: backend.status, message: service.message },
      };
    };

    const knownDownloadIds = new Set<string>();
    const downloads = new DownloadManager(
      () => activeDownloadDir(),
      () => {
        const list = downloads.list();
        let startedNew = false;
        for (const item of list) {
          if (!knownDownloadIds.has(item.id)) {
            knownDownloadIds.add(item.id);
            if (item.state === 'progressing') startedNew = true;
          }
        }
        if (!list.length && overlays.downloadsOpen) {
          overlays.downloadsOpen = false;
          overlays.downloadsView.setVisible(false);
        } else if (startedNew) {
          overlays.setDownloadsOpen(true);
          return;
        }
        emit();
      },
      (file) => shell.openPath(file),
      (file) => shell.showItemInFolder(file),
      (message) => emit({ type: 'error', message }),
      () => autofillAndDownloadPrefs.downloadAskSave,
    );

    registerMainIpcHandlers({
      win,
      profileDir: profile,
      development,
      getDev: () => dev,
      getQuitting: () => quitting,
      getProfileChanging: () => profileChanging,
      getCurrentProfile: () => currentProfile,
      setCurrentProfile: (p) => { currentProfile = p; },
      getProfiles: () => profiles,
      setProfiles: (p) => { profiles = p; },
      setNeedsProfileOnboarding: (v) => { needsProfileOnboarding = v; },
      activePartition,
      activeDownloadDir,
      autofillAndDownloadPrefs,
      tabs,
      tabStore,
      repository,
      service,
      host,
      downloads,
      passwords,
      images,
      toolResults,
      artifacts,
      overlays,
      historyConfirmation,
      bookmarkedUrls,
      syncBookmarkedUrls,
      emit,
      snapshot,
      changeProfile,
      openIncognitoWindow,
      prepareModal,
      modalEnvCredentials: modalCredentials,
      syncAiPrefs,
      incognitoHandlers,
      getAiFloatWin: () => aiFloatWin,
      setAiFloatWin: (w) => { aiFloatWin = w; },
      getAiFloatPinned: () => aiFloatPinned,
      setAiFloatPinned: (p) => { aiFloatPinned = p; },
      getAiFloatBounds: () => aiFloatBounds,
      setAiFloatBounds: (b) => { aiFloatBounds = b; },
      uiDir,
      panelPreloadPath,
    });

    ensurePartition(activePartition());
    win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
    win.webContents.on('will-navigate', (event) => event.preventDefault());
    win.webContents.on('before-input-event', (event, input) => {
      if (historyConfirmation.open || tabs.shortcut(input)) event.preventDefault();
    });
    win.on('resize', () => {
      tabs.layout();
      overlays.repositionVisible();
    });
    win.on('blur', () => overlays.handleBlur());
    win.on('closed', () => {
      host.reset();
      tabs.destroy();
      if (aiFloatWin && !aiFloatWin.isDestroyed()) aiFloatWin.close();
      overlays.closeAllViews();
    });

    const restored = {
      items: tabStore.tabs.items?.length ? tabStore.tabs.items : tabStore.tabs.urls.map((url) => ({ url, chatId: '', sideOpen: false })),
      active: tabStore.tabs.active,
    };
    for (const item of restored.items.length ? restored.items : [{ url: '', chatId: '', sideOpen: false }]) {
      const href = /^https?:/.test(item.url) || isInternalUrl(item.url) ? item.url : '';
      tabs.create(href, { chatId: item.chatId || '', sideOpen: !!item.sideOpen });
    }
    if (tabs.items[restored.active]) tabs.select(tabs.items[restored.active].id);
    if (development) {
      dev = await attachDevelopment({
        win,
        tabs,
        overlays: overlays.devOverlays(),
        busy: () => service.busy || !!host.active || !!backend.state.running,
        backendPid: () => backend.child?.pid,
        backendStatus: () => backend.status,
        restartBackend: async () => {
          await service.stop();
          await service.start();
          emit();
        },
      });
    }

    await win.loadFile(path.join(uiDir, 'index.html'));
    if (tabs.side) prepareModal();
    await overlays.loadAll();
    for (const wc of [win.webContents, ...overlays.allViews().map((v) => v.webContents)]) {
      void wc.setVisualZoomLevelLimits(1, 1).catch(() => {});
    }
    void service.start().catch(() => {}).finally(() => dev?.ready());
  })
  .catch((error) => {
    dialog.showErrorBox('DV-AGENT 启动失败', String(error.message));
    app.exit(1);
  });

app.on('before-quit', (event) => {
  if (!quitting && (backend || repository)) {
    event.preventDefault();
    quitting = true;
    host?.reset();
    void (async () => {
      if (host) await host.builtinMcp.dispose().catch(() => {});
      else if (browserMcpHost) await browserMcpHost.dispose().catch(() => {});
      if (service) await service.stop();
      if (tabStore) await tabStore.save();
      if (repository) await repository.close();
    })()
      .catch((error) => dialog.showErrorBox('Data save failed', error.message))
      .finally(() => app.quit());
  }
});
app.on('window-all-closed', () => app.quit());
