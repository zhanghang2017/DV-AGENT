import { createHash } from 'node:crypto';
import { mkdir, rm } from 'node:fs/promises';
import path from 'node:path';
import { chromium, type Browser, type BrowserContext, type Page } from 'playwright';
import { createConnection } from '@playwright/mcp';
import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { InMemoryTransport } from '@modelcontextprotocol/sdk/inMemory.js';
import type { Server } from '@modelcontextprotocol/sdk/server/index.js';
import type { Tabs } from './tabs.js';
import { ProtectedElectronCdpBridge, redactCdpCredentials } from './electron-cdp-bridge.js';
import type { BuiltinMcpService, BuiltinMcpStatus, BuiltinMcpToolDefinition } from './builtin-mcp.js';
import {
  getBrowserToolCapabilities,
  OFFICIAL_EVAL_TOOLS,
  OFFICIAL_FILE_UPLOAD_TOOLS,
  OFFICIAL_NAVIGATION_TOOLS,
  OFFICIAL_READONLY_TOOLS,
  OFFICIAL_TAB_TOOLS,
  OFFICIAL_WRITE_TOOLS,
  type ToolCapabilities,
} from './tool-capabilities.js';

export {
  getBrowserToolCapabilities,
  OFFICIAL_EVAL_TOOLS,
  OFFICIAL_FILE_UPLOAD_TOOLS,
  OFFICIAL_NAVIGATION_TOOLS,
  OFFICIAL_READONLY_TOOLS,
  OFFICIAL_TAB_TOOLS,
  OFFICIAL_WRITE_TOOLS,
  type ToolCapabilities,
};

type PlaywrightMcpConfig = NonNullable<Parameters<typeof createConnection>[0]>;

export type BrowserExecutionPhase = 'not_started' | 'running' | 'completed' | 'failed' | 'unknown' | 'verified';

export type BrowserExecutionState = 'idle' | 'executing' | 'cancelling' | 'outcome_unknown' | 'recovering';

export interface TabExecutionRecord {
  tabId: string;
  state: BrowserExecutionState;
  previousState?: BrowserExecutionState;
  runId?: string;
  tool?: string;
  reason?: string;
  updatedAt: number;
}

export interface TabQuarantineLease {
  tabId: string;
  runId: string;
  tool: string;
  reason: string;
  startedAt: number;
  executionState: 'outcome_unknown';
}

export interface BrowserTarget {
  runId: string;
  profileId: string;
  tabId: string;
  pageRevision: number;
}

export interface BrowserExecutionError extends Error {
  code: string;
  executionStarted: boolean;
  phase: BrowserExecutionPhase;
  executionState: BrowserExecutionPhase;
}

export interface BrowserCallContext {
  authorize?: (scope: string, detail: string, options?: { critical?: boolean }) => Promise<void>;
  verifyTarget?: () => void;
}

/**
 * Converts discovered official `@playwright/mcp` tools verbatim into OpenAI function tool definitions,
 * preserving the upstream inputSchema and tagging the trusted MCP source.
 */
export function officialToolsToOpenAiSchemas(tools: readonly BuiltinMcpToolDefinition[]): Array<{
  type: 'function';
  function: { name: string; description: string; parameters: Record<string, unknown> };
  mcpSource: 'official_playwright_mcp';
  capabilities: ToolCapabilities;
  annotations?: Record<string, unknown>;
}> {
  return tools.map((item) => ({
    type: 'function' as const,
    function: {
      name: item.name,
      description: item.description || item.name,
      parameters: item.inputSchema ?? { type: 'object', properties: {} },
    },
    mcpSource: 'official_playwright_mcp' as const,
    capabilities: getBrowserToolCapabilities(item.name),
    ...(item.annotations ? { annotations: item.annotations } : {}),
  }));
}

export interface BrowserMcpCallResult {
  source: 'official_playwright_mcp';
  tool: string;
  runId: string;
  profileId: string;
  tabId: string;
  pageRevision: number;
  executionState: 'completed';
  content: Array<Record<string, unknown>>;
  contentHash?: string;
  playwrightOutputs?: string[];
  outputDir?: string;
  structuredContent?: unknown;
}

export function normalizePlaywrightMcpOutput(
  toolName: string,
  rawContent: Array<Record<string, unknown>>,
  structuredContent: unknown,
): {
  content: Array<Record<string, unknown>>;
  playwrightOutputs: string[];
  contentHash: string;
} {
  const playwrightOutputs: string[] = [];
  const seenOutputs = new Set<string>();
  const linkRe = /\[[^\]]*\]\(([^)]*playwright-mcp-output[^)]+)\)/gi;
  const codeBlockRe = /\n?### Ran Playwright code[\s\S]*$/i;

  const projected = rawContent.map((block) => {
    if (!block || typeof block !== 'object') return block;
    if (block.type === 'text' && typeof block.text === 'string') {
      let text = block.text;
      let m: RegExpExecArray | null;
      while ((m = linkRe.exec(text)) !== null) {
        const ref = m[1]?.trim();
        if (ref && !seenOutputs.has(ref)) {
          seenOutputs.add(ref);
          playwrightOutputs.push(ref);
        }
      }
      if (toolName === 'browser_evaluate' && /^### Result\b/m.test(text)) {
        text = text.replace(codeBlockRe, '').trimEnd();
      }
      return { ...block, text };
    }
    return block;
  });

  const hashPayload = structuredContent !== undefined
    ? JSON.stringify(structuredContent)
    : JSON.stringify(projected.map((b) => (b?.type === 'text' ? b.text : b)));
  const contentHash = createHash('sha256').update(hashPayload).digest('hex');

  return { content: projected, playwrightOutputs, contentHash };
}

export interface BrowserExecutionProvider {
  listTools(): Promise<BuiltinMcpToolDefinition[]>;
  hasTool?(name: string): Promise<boolean>;
  getRunOutputDir?(runId: string): string;
  isTabQuarantined?(tabId: string): boolean;
  getTabExecutionState?(tabId: string): TabExecutionRecord;
  beginTabRecovery?(tabId: string): void;
  failTabRecovery?(tabId: string): void;
  completeTabRecovery?(tabId: string): void;
  clearTabQuarantine?(tabId: string): void;
  call(
    target: BrowserTarget,
    name: string,
    args: Record<string, unknown>,
    signal: AbortSignal,
    context?: BrowserCallContext,
  ): Promise<unknown>;
  release(runId: string): Promise<void>;
  invalidateTab?(tabId: string, options?: { clearQuarantine?: boolean }): void;
  dispose?(): Promise<void>;
}

export interface BrowserMcpHostOptions {
  tabs: Pick<Tabs, 'get' | 'getCdpTargetId'>;
  endpoint?: string | (() => string | Promise<string>);
  cdpBridge?: ProtectedElectronCdpBridge;
  outputDir: string;
  connectOverCDP?: (endpoint: string, options?: { headers?: Record<string, string> }) => Promise<Browser>;
  blockedTools?: Iterable<string>;
  bindTimeoutMs?: number;
  disconnectWhenIdle?: boolean;
  mcpConfig?: Partial<PlaywrightMcpConfig>;
}

/**
 * Tools excluded by default from the published official Playwright MCP catalog.
 * `browser_run_code_unsafe` allows arbitrary server-side Playwright code execution and is disabled by default.
 */
export const DEFAULT_BLOCKED_OFFICIAL_TOOLS = new Set<string>([
  'browser_run_code_unsafe',
]);

export function browserExecutionError(
  code: string,
  message: string,
  phase: BrowserExecutionPhase,
): BrowserExecutionError {
  return Object.assign(new Error(redactCdpCredentials(message)), {
    code,
    phase,
    executionState: phase,
    executionStarted: phase !== 'not_started',
  });
}

function isAbortError(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false;
  const name = (error as { name?: unknown }).name;
  const code = (error as { code?: unknown }).code;
  return name === 'AbortError' || code === 'ABORT_ERR';
}

function isTransportOrCloseError(error: unknown): boolean {
  const msg = String((error as { message?: unknown })?.message ?? error ?? '').toLowerCase();
  return (
    msg.includes('target page, context or browser has been closed') ||
    msg.includes('target closed') ||
    msg.includes('browser has been closed') ||
    msg.includes('session closed') ||
    msg.includes('connection closed') ||
    msg.includes('transport closed')
  );
}

const READONLY_BROWSER_OBSERVATION_TOOLS = new Set([
  'browser_take_screenshot',
  'browser_snapshot',
  'browser_console_messages',
  'browser_network_requests',
]);

function isReadonlyBrowserObservationCall(name: string, args: unknown): boolean {
  if (READONLY_BROWSER_OBSERVATION_TOOLS.has(name)) return true;
  if (name === 'browser_tabs') {
    const action = (args && typeof args === 'object' ? (args as { action?: unknown }).action : undefined);
    return action === 'list' || action === 'select';
  }
  return false;
}

function extractMcpErrorText(content: unknown): string {
  if (!Array.isArray(content)) return 'Official Playwright MCP tool error';
  const parts = content
    .filter((item): item is { type: string; text?: string } => !!item && typeof item === 'object' && (item as { type?: unknown }).type === 'text')
    .map((item) => String(item.text ?? '').trim())
    .filter(Boolean);
  return parts.join('\n') || 'Official Playwright MCP tool error';
}

/**
 * Wraps a raw Electron CDP BrowserContext so official @playwright/mcp can ONLY observe
 * and interact with the explicitly authorized Page(s) for a single DesktopHost session.
 * Never exposes the Electron shell window, other profiles, or unauthorized sibling tabs,
 * and never closes the underlying Electron BrowserContext on MCP teardown.
 */
function createHostScopedBrowserContext(rawContext: BrowserContext, getAuthorizedPages: () => Page[]): BrowserContext {
  return new Proxy(rawContext, {
    get(target, prop) {
      if (prop === 'pages') {
        return () => getAuthorizedPages().filter((p) => !p.isClosed());
      }
      if (prop === 'newPage') {
        return async () => {
          throw new Error('Tab creation is controlled by DesktopHost; use authorized tab lifecycle');
        };
      }
      if (prop === 'close') {
        return async () => {
          // Never close the user's Electron BrowserContext when an MCP session ends.
        };
      }
      if (prop === 'on' || prop === 'addListener' || prop === 'once') {
        return (event: string, listener: (...args: unknown[]) => void) => {
          if (event === 'page') {
            const filtered = (...args: unknown[]) => {
              const page = args[0] as Page;
              if (getAuthorizedPages().includes(page)) {
                listener(...args);
              }
            };
            return (target[prop] as (ev: string, fn: (...a: unknown[]) => void) => unknown)(event, filtered);
          }
          return (target[prop] as (ev: string, fn: (...a: unknown[]) => void) => unknown)(event, listener);
        };
      }
      const value = Reflect.get(target, prop, target);
      return typeof value === 'function' ? value.bind(target) : value;
    },
  });
}

interface CachedPageBinding {
  targetId: string;
  page: Page;
}

interface ScopedMcpSession {
  key: string;
  runId: string;
  tabId: string;
  targetId: string;
  page: Page;
  server: Server;
  client: Client;
  closed: boolean;
}

/**
 * Trusted in-process host for the unmodified official `@playwright/mcp` server.
 * - Connects to Electron's loopback CDP strictly inside Electron Main Process memory.
 * - Resolves pages exclusively by authoritative Electron CDP `targetId` (never by URL or index).
 * - Isolates every `(runId, tabId)` session via a Host-scoped `BrowserContext` proxy.
 * - Enforces explicit execution phases (`not_started`, `completed`, `failed`, `unknown`) and
 *   quarantines tabs with unknown in-flight operations until settled.
 */
export class BrowserMcpHost implements BrowserExecutionProvider, BuiltinMcpService<BrowserTarget> {
  readonly id = 'playwright';
  readonly name = 'Playwright MCP';
  readonly version = '0.0.88';
  private _status: BuiltinMcpStatus = 'idle';
  private _lastError: string | undefined;
  private browser: Browser | null = null;
  private connecting: Promise<Browser> | null = null;
  private pageBindings = new Map<string, CachedPageBinding>();
  private sessions = new Map<string, ScopedMcpSession>();
  private runSessions = new Map<string, Set<string>>();
  private quarantinedTabs = new Map<string, TabQuarantineLease>();
  private tabStates = new Map<string, TabExecutionRecord>();
  private activeLeases = new Map<string, { runId: string; tabId: string; tool: string; phase: BrowserExecutionPhase; startedAt: number }>();
  private releasingRuns = new Set<string>();
  private disposed = false;
  private catalogCache: BuiltinMcpToolDefinition[] | null = null;
  private catalogLoading: Promise<BuiltinMcpToolDefinition[]> | null = null;

  get status(): BuiltinMcpStatus {
    return this._status;
  }

  get lastError(): string | undefined {
    return this._lastError;
  }

  private readonly blockedTools: Set<string>;
  private readonly bindTimeoutMs: number;
  private readonly disconnectWhenIdle: boolean;
  private readonly connectFn: (endpoint: string, options?: { headers?: Record<string, string> }) => Promise<Browser>;
  private readonly cdpBridge: ProtectedElectronCdpBridge | null;
  private readonly ownsCdpBridge: boolean;

  constructor(private readonly options: BrowserMcpHostOptions) {
    this.blockedTools = new Set(options.blockedTools ?? DEFAULT_BLOCKED_OFFICIAL_TOOLS);
    this.bindTimeoutMs = options.bindTimeoutMs ?? 5_000;
    this.disconnectWhenIdle = options.disconnectWhenIdle ?? false;
    this.connectFn = options.connectOverCDP ?? ((endpoint, opts) => chromium.connectOverCDP(endpoint, opts));
    if (options.cdpBridge) {
      this.cdpBridge = options.cdpBridge;
      this.ownsCdpBridge = false;
    } else if (!options.endpoint) {
      this.cdpBridge = new ProtectedElectronCdpBridge();
      this.ownsCdpBridge = true;
    } else {
      this.cdpBridge = null;
      this.ownsCdpBridge = false;
    }
  }

  getRunOutputDir(runId: string): string {
    const safe = String(runId || 'default').replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 64) || 'default';
    return path.join(this.options.outputDir, safe);
  }

  private buildMcpConfig(runId?: string): PlaywrightMcpConfig {
    const outputDir = runId ? this.getRunOutputDir(runId) : this.options.outputDir;
    return {
      webmcp: false,
      imageResponses: 'allow',
      outputDir,
      allowUnrestrictedFileAccess: false,
      ...this.options.mcpConfig,
    };
  }

  async connect(): Promise<void> {
    await this.listTools();
  }

  async reconnect(): Promise<BuiltinMcpToolDefinition[]> {
    this.catalogCache = null;
    this._lastError = undefined;
    return this.listTools();
  }

  /**
   * Discovers the exact tool catalog from the pinned official `@playwright/mcp` server
   * via paginated MCP `tools/list`, applying Host security exclusions (e.g. `browser_run_code_unsafe`).
   */
  async listTools(): Promise<BuiltinMcpToolDefinition[]> {
    if (this.catalogCache) {
      return this.catalogCache.map((tool) => ({ ...tool }));
    }
    if (!this.catalogLoading) {
      this._status = 'connecting';
      this.catalogLoading = (async () => {
        const server = await createConnection(this.buildMcpConfig());
        const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair();
        await server.connect(serverTransport);
        const client = new Client({ name: 'dv-agent-catalog-discovery', version: '0.4.0' }, { capabilities: {} });
        await client.connect(clientTransport);
        try {
          const all: BuiltinMcpToolDefinition[] = [];
          let cursor: string | undefined;
          do {
            const page = await client.listTools(cursor ? { cursor } : undefined);
            for (const item of page.tools ?? []) {
              if (this.blockedTools.has(item.name)) continue;
              all.push({
                name: item.name,
                description: item.description,
                inputSchema: (item.inputSchema ?? { type: 'object', properties: {} }) as Record<string, unknown>,
                ...(item.annotations ? { annotations: item.annotations as Record<string, unknown> } : {}),
              });
            }
            cursor = page.nextCursor;
          } while (cursor);
          this.catalogCache = all;
          this._status = 'ready';
          this._lastError = undefined;
          return all;
        } catch (error) {
          this._status = 'error';
          this._lastError = error instanceof Error ? error.message : String(error);
          throw error;
        } finally {
          await client.close().catch(() => {});
          await server.close().catch(() => {});
        }
      })().finally(() => {
        this.catalogLoading = null;
      });
    }
    const list = await this.catalogLoading;
    return list.map((tool) => ({ ...tool }));
  }

  /**
   * Returns whether a given tool name is currently published by the official MCP catalog
   * (excluding blocked tools).
   */
  async hasTool(name: string): Promise<boolean> {
    if (this.blockedTools.has(name)) return false;
    const tools = await this.listTools();
    return tools.some((t) => t.name === name);
  }

  private setTabState(
    tabId: string,
    state: BrowserExecutionState,
    meta?: { runId?: string; tool?: string; reason?: string },
  ): void {
    const prev = this.tabStates.get(tabId)?.state;
    if (state === 'idle') {
      this.tabStates.delete(tabId);
      return;
    }
    this.tabStates.set(tabId, {
      tabId,
      state,
      ...(prev && prev !== state ? { previousState: prev } : {}),
      ...(meta?.runId ? { runId: meta.runId } : {}),
      ...(meta?.tool ? { tool: meta.tool } : {}),
      ...(meta?.reason ? { reason: meta.reason } : {}),
      updatedAt: Date.now(),
    });
  }

  private markTabOutcomeUnknown(tabId: string, runId: string, tool: string, reason: string, startedAt: number): void {
    const safeReason = this.sanitizeError(reason);
    this.quarantinedTabs.set(tabId, {
      tabId,
      runId,
      tool,
      reason: safeReason,
      startedAt,
      executionState: 'outcome_unknown',
    });
    this.setTabState(tabId, 'outcome_unknown', { runId, tool, reason: safeReason });
  }

  private sanitizeError(error: unknown): string {
    if (this.cdpBridge) return this.cdpBridge.sanitizeError(error);
    return redactCdpCredentials(error instanceof Error ? error.message : String(error ?? ''));
  }

  getTabExecutionState(tabId: string): TabExecutionRecord {
    return this.tabStates.get(tabId) ?? { tabId, state: 'idle', updatedAt: Date.now() };
  }

  isTabQuarantined(tabId: string): boolean {
    return this.quarantinedTabs.has(tabId);
  }

  getTabQuarantine(tabId: string): TabQuarantineLease | undefined {
    return this.quarantinedTabs.get(tabId);
  }

  beginTabRecovery(tabId: string): void {
    const existing = this.quarantinedTabs.get(tabId);
    if (existing) {
      this.setTabState(tabId, 'recovering', { runId: existing.runId, tool: existing.tool, reason: existing.reason });
    }
  }

  failTabRecovery(tabId: string): void {
    const existing = this.quarantinedTabs.get(tabId);
    if (existing) {
      this.setTabState(tabId, 'outcome_unknown', { runId: existing.runId, tool: existing.tool, reason: existing.reason });
    } else {
      this.setTabState(tabId, 'idle');
    }
  }

  completeTabRecovery(tabId: string): void {
    this.quarantinedTabs.delete(tabId);
    this.setTabState(tabId, 'idle');
  }

  clearTabQuarantine(tabId: string): void {
    this.completeTabRecovery(tabId);
  }

  async onProfileChanged(previousProfileId?: string, nextProfileId?: string): Promise<void> {
    if (previousProfileId) {
      this.cdpBridge?.detachProfile(previousProfileId);
    }
    if (typeof nextProfileId === 'string') {
      this.cdpBridge?.setActiveProfile(nextProfileId);
    } else if (!previousProfileId) {
      this.cdpBridge?.detachAll();
    }
    this.pageBindings.clear();
    // Clear quarantine/state entries whose tabs no longer exist after profile switch,
    // while preserving quarantine on any tab that is somehow still alive.
    for (const tabId of [...this.quarantinedTabs.keys(), ...this.tabStates.keys()]) {
      let alive = false;
      try {
        const tab = this.options.tabs.get(tabId);
        alive = Boolean(tab?.view?.webContents && !tab.view.webContents.isDestroyed?.());
      } catch {
        alive = false;
      }
      if (!alive) {
        this.quarantinedTabs.delete(tabId);
        this.tabStates.delete(tabId);
      }
    }
    const closing = [...this.sessions.values()].map((s) => this.closeSession(s));
    this.sessions.clear();
    this.runSessions.clear();
    await Promise.all(closing);
    if (this.browser) {
      const b = this.browser;
      this.browser = null;
      await b.close().catch(() => {});
    }
  }

  invalidateTab(tabId: string, options?: { clearQuarantine?: boolean }): void {
    this.pageBindings.delete(tabId);
    this.cdpBridge?.detachTab(tabId);
    if (options?.clearQuarantine) {
      this.quarantinedTabs.delete(tabId);
      this.setTabState(tabId, 'idle');
    }
    for (const [key, session] of [...this.sessions.entries()]) {
      if (session.tabId === tabId) {
        this.sessions.delete(key);
        this.runSessions.get(session.runId)?.delete(key);
        void this.closeSession(session);
      }
    }
  }

  private async closeSession(session: ScopedMcpSession): Promise<void> {
    if (session.closed) return;
    session.closed = true;
    await session.client.close().catch(() => {});
    await session.server.close().catch(() => {});
  }

  private async ensureBrowser(
    signal: AbortSignal,
    overrideConn?: { endpoint: string; headers?: Record<string, string> },
  ): Promise<Browser> {
    if (signal.aborted) {
      throw browserExecutionError('ABORTED', '操作已取消', 'not_started');
    }
    if (this.browser && this.browser.isConnected()) {
      return this.browser;
    }
    if (!this.connecting) {
      this.connecting = (async () => {
        const endpoint = overrideConn?.endpoint ?? (
          typeof this.options.endpoint === 'function'
            ? await this.options.endpoint()
            : this.options.endpoint
        );
        if (!endpoint || !String(endpoint).trim()) {
          throw browserExecutionError('PLAYWRIGHT_ENDPOINT_UNAVAILABLE', 'Playwright CDP 连接地址不可用', 'not_started');
        }
        const browser = await this.connectFn(
          String(endpoint).trim(),
          overrideConn?.headers ? { headers: overrideConn.headers } : undefined,
        );
        browser.on('disconnected', () => {
          if (this.browser === browser) {
            this.browser = null;
            this.pageBindings.clear();
            for (const session of this.sessions.values()) {
              void this.closeSession(session);
            }
            this.sessions.clear();
          }
        });
        this.browser = browser;
        return browser;
      })().finally(() => {
        this.connecting = null;
      });
    }
    try {
      return await this.connecting;
    } catch (error) {
      if ((error as Partial<BrowserExecutionError>)?.phase) throw error;
      throw browserExecutionError(
        'PLAYWRIGHT_CONNECT_FAILED',
        `无法连接官方 Playwright MCP 浏览器宿主: ${this.sanitizeError(error)}`,
        'not_started',
      );
    }
  }

  private assertLiveTarget(target: BrowserTarget): { tab: ReturnType<Tabs['get']> } {
    let tab: ReturnType<Tabs['get']>;
    try {
      tab = this.options.tabs.get(target.tabId);
    } catch {
      this.invalidateTab(target.tabId, { clearQuarantine: true });
      throw browserExecutionError('TAB_CLOSED', '目标标签已关闭', 'not_started');
    }
    const wc = tab.view?.webContents;
    if (!wc || wc.isDestroyed?.()) {
      this.invalidateTab(target.tabId, { clearQuarantine: true });
      throw browserExecutionError('TAB_CLOSED', '目标标签页已销毁', 'not_started');
    }
    if (typeof target.pageRevision === 'number' && tab.revision !== target.pageRevision) {
      throw browserExecutionError('STALE_PAGE_REVISION', '目标页面已导航变化，请重新读取页面状态', 'not_started');
    }
    return { tab };
  }

  private async findPageByTargetId(browser: Browser, expectedTargetId: string, signal: AbortSignal): Promise<Page | null> {
    const deadline = Date.now() + this.bindTimeoutMs;
    while (Date.now() < deadline) {
      if (signal.aborted) {
        throw browserExecutionError('ABORTED', '操作已取消', 'not_started');
      }
      if (!browser.isConnected()) return null;
      for (const context of browser.contexts()) {
        for (const page of context.pages()) {
          if (page.isClosed()) continue;
          let cdp: Awaited<ReturnType<typeof context.newCDPSession>> | null = null;
          try {
            cdp = await context.newCDPSession(page);
            const info = await cdp.send('Target.getTargetInfo');
            if (info?.targetInfo?.targetId === expectedTargetId) {
              return page;
            }
          } catch {
            // Page may be closing or detaching; continue scanning.
          } finally {
            if (cdp) await cdp.detach().catch(() => {});
          }
        }
      }
      await new Promise((resolve) => setTimeout(resolve, 60));
    }
    return null;
  }

  private async bindPage(target: BrowserTarget, signal: AbortSignal): Promise<{ page: Page; targetId: string }> {
    const { tab } = this.assertLiveTarget(target);
    let targetId: string;
    let overrideConn: { endpoint: string; headers?: Record<string, string> } | undefined;

    if (this.cdpBridge) {
      try {
        const attached = await this.cdpBridge.attachTab(target.tabId, tab.view.webContents, target.profileId || '');
        targetId = attached.targetId;
        overrideConn = { endpoint: attached.endpoint, headers: attached.headers };
      } catch (error) {
        this.invalidateTab(target.tabId);
        throw browserExecutionError(
          'TARGET_BIND_FAILED',
          `无法通过受保护 CDP 桥绑定目标标签页: ${this.sanitizeError(error)}`,
          'not_started',
        );
      }
    } else {
      try {
        targetId = await this.options.tabs.getCdpTargetId(target.tabId);
      } catch (error) {
        this.invalidateTab(target.tabId);
        throw browserExecutionError(
          'TARGET_BIND_FAILED',
          `无法解析目标标签页 CDP 身份: ${this.sanitizeError(error)}`,
          'not_started',
        );
      }
    }

    const browser = await this.ensureBrowser(signal, overrideConn);
    const cached = this.pageBindings.get(target.tabId);
    if (cached && cached.targetId === targetId && !cached.page.isClosed()) {
      return { page: cached.page, targetId };
    }

    const page = await this.findPageByTargetId(browser, targetId, signal);
    if (!page) {
      this.invalidateTab(target.tabId);
      throw browserExecutionError('TARGET_NOT_FOUND', '未能将目标标签页绑定到官方 Playwright MCP 页面实例', 'not_started');
    }

    this.pageBindings.set(target.tabId, { targetId, page });
    page.once('close', () => {
      const current = this.pageBindings.get(target.tabId);
      if (current?.page === page) {
        this.pageBindings.delete(target.tabId);
      }
      // Controlled page destruction safely lifts any prior quarantine on this tab.
      this.invalidateTab(target.tabId, { clearQuarantine: true });
    });
    return { page, targetId };
  }

  private async getOrCreateSession(
    target: BrowserTarget,
    page: Page,
    targetId: string,
  ): Promise<ScopedMcpSession> {
    const key = `${target.runId}::${target.tabId}`;
    const existing = this.sessions.get(key);
    if (existing && !existing.closed && existing.targetId === targetId && existing.page === page && !existing.page.isClosed()) {
      return existing;
    }
    if (existing) {
      this.sessions.delete(key);
      await this.closeSession(existing);
    }

    const runDir = this.getRunOutputDir(target.runId);
    await mkdir(runDir, { recursive: true });
    const rawContext = page.context();
    const scopedContext = createHostScopedBrowserContext(rawContext, () => (page.isClosed() ? [] : [page]));
    const server = await createConnection(this.buildMcpConfig(target.runId), async () => scopedContext);
    const [clientTransport, serverTransport] = InMemoryTransport.createLinkedPair();
    await server.connect(serverTransport);
    const client = new Client({ name: `dv-agent-run-${target.runId}`, version: '0.4.0' }, { capabilities: {} });
    await client.connect(clientTransport);

    const session: ScopedMcpSession = {
      key,
      runId: target.runId,
      tabId: target.tabId,
      targetId,
      page,
      server,
      client,
      closed: false,
    };
    if (this.disposed || this.releasingRuns.has(target.runId)) {
      await this.closeSession(session);
      throw browserExecutionError('ABORTED', '任务已释放或宿主已关闭', 'not_started');
    }
    this.sessions.set(key, session);
    let keys = this.runSessions.get(target.runId);
    if (!keys) {
      keys = new Set();
      this.runSessions.set(target.runId, keys);
    }
    keys.add(key);
    return session;
  }

  async call(
    target: BrowserTarget,
    name: string,
    args: Record<string, unknown>,
    signal: AbortSignal,
    context?: BrowserCallContext,
  ): Promise<BrowserMcpCallResult> {
    if (!target || typeof target.runId !== 'string' || !target.runId || typeof target.tabId !== 'string' || !target.tabId) {
      throw browserExecutionError('INVALID_TARGET', '缺少权威浏览器目标标识', 'not_started');
    }
    if (signal.aborted) {
      throw browserExecutionError('ABORTED', '操作已取消', 'not_started');
    }
    if (this.blockedTools.has(name)) {
      throw browserExecutionError('TOOL_BLOCKED_BY_POLICY', `安全策略已禁用工具: ${name}`, 'not_started');
    }
    const allowed = await this.hasTool(name);
    if (!allowed) {
      throw browserExecutionError('UNSUPPORTED_TOOL', `官方 Playwright MCP 未注册工具: ${name}`, 'not_started');
    }

    if (this.disposed || this.releasingRuns.has(target.runId)) {
      throw browserExecutionError('ABORTED', '任务已释放或宿主已关闭', 'not_started');
    }

    // If a prior aborted/unknown operation on this tab has not been verified or destroyed,
    // keep the tab quarantined until explicitly verified or the page is closed.
    const currentState = this.tabStates.get(target.tabId);
    if (currentState?.state === 'recovering') {
      throw browserExecutionError(
        'TAB_RECOVERING',
        '目标标签页正在执行可信状态恢复，请等待恢复完成',
        'not_started',
      );
    }
    const quarantine = this.quarantinedTabs.get(target.tabId);
    if (quarantine) {
      throw browserExecutionError(
        'TAB_QUARANTINED',
        `目标标签页仍有未确认完成的异步操作 (${quarantine.tool})，已保持隔离状态，需等待页面销毁或人工/可信状态确认后解除`,
        'not_started',
      );
    }

    // Re-verify target identity and revision before binding.
    context?.verifyTarget?.();
    const { page, targetId } = await this.bindPage(target, signal);

    if (signal.aborted || this.disposed || this.releasingRuns.has(target.runId)) {
      throw browserExecutionError('ABORTED', '操作已取消', 'not_started');
    }
    context?.verifyTarget?.();
    this.assertLiveTarget(target);

    const session = await this.getOrCreateSession(target, page, targetId);

    // Final check right before dispatching tools/call.
    if (signal.aborted || this.disposed || this.releasingRuns.has(target.runId)) {
      throw browserExecutionError('ABORTED', '操作已取消', 'not_started');
    }
    context?.verifyTarget?.();
    this.assertLiveTarget(target);

    const leaseKey = `${target.runId}::${target.tabId}::${Date.now()}`;
    const lease = {
      runId: target.runId,
      tabId: target.tabId,
      tool: name,
      phase: 'running' as BrowserExecutionPhase,
      startedAt: Date.now(),
    };
    this.activeLeases.set(leaseKey, lease);
    this.setTabState(target.tabId, 'executing', { runId: target.runId, tool: name });

    let settled = false;
    let onAbort: (() => void) | undefined;
    let onPageClose: (() => void) | undefined;
    let onBrowserDisconnect: (() => void) | undefined;
    const browserRef = this.browser;

    const rawArgs = args ?? {};
    const forwardedArgs =
      typeof rawArgs.filename === 'string' && rawArgs.filename.trim()
        ? {
            ...rawArgs,
            filename: path.join(this.getRunOutputDir(target.runId), path.basename(rawArgs.filename.trim())),
          }
        : rawArgs;

    const callPromise = session.client.callTool(
      { name, arguments: forwardedArgs },
      undefined,
      { signal },
    );

    const raceFailure = new Promise<never>((_resolve, reject) => {
      const failUnknown = (code: string, message: string, shouldQuarantine: boolean, isAbort = false) => {
        if (settled) return;
        settled = true;
        lease.phase = 'unknown';
        if (isAbort) {
          this.setTabState(target.tabId, 'cancelling', { runId: target.runId, tool: name, reason: message });
        }
        if (shouldQuarantine) {
          // Persistent lifecycle-bound quarantine (never auto-lifted by a fixed timer).
          // Lifted only when the page is destroyed or explicitly cleared after trusted verification/handoff.
          this.markTabOutcomeUnknown(target.tabId, target.runId, name, message, lease.startedAt);
        } else {
          this.setTabState(target.tabId, 'idle');
        }
        this.sessions.delete(session.key);
        // Allow MCP notifications/cancelled to flush over transport before closing session.
        queueMicrotask(() => {
          void this.closeSession(session);
        });
        reject(browserExecutionError(code, message, 'unknown'));
      };
      onAbort = () => failUnknown('EXECUTION_ABORTED_UNKNOWN', '操作已开始后被取消，页面执行结果未知，禁止自动重试', true, true);
      onPageClose = () => {
        this.invalidateTab(target.tabId, { clearQuarantine: true });
        failUnknown('EXECUTION_PAGE_CLOSED_UNKNOWN', '操作已开始后目标标签页关闭，执行结果未知，禁止自动重试', false);
      };
      onBrowserDisconnect = () => {
        this.pageBindings.clear();
        failUnknown('EXECUTION_DISCONNECTED_UNKNOWN', '操作已开始后 Playwright MCP 连接断开，执行结果未知，禁止自动重试', true);
      };
      signal.addEventListener('abort', onAbort, { once: true });
      page.once('close', onPageClose);
      browserRef?.once('disconnected', onBrowserDisconnect);
    });

    const isReadonlyObs = isReadonlyBrowserObservationCall(name, args);

    try {
      const rawResult = await Promise.race([callPromise, raceFailure]);
      settled = true;

      if ((rawResult as { isError?: boolean })?.isError) {
        const message = this.sanitizeError(extractMcpErrorText((rawResult as { content?: unknown }).content));
        if (isTransportOrCloseError(message)) {
          if (!page.isClosed() && !isReadonlyObs) {
            this.markTabOutcomeUnknown(target.tabId, target.runId, name, message, lease.startedAt);
          } else {
            if (page.isClosed()) {
              this.invalidateTab(target.tabId, { clearQuarantine: true });
            } else {
              this.setTabState(target.tabId, 'idle');
            }
          }
          this.sessions.delete(session.key);
          void this.closeSession(session);
          if (isReadonlyObs) {
            throw browserExecutionError('PLAYWRIGHT_MCP_TOOL_ERROR', message, 'failed');
          }
          throw browserExecutionError('EXECUTION_OUTCOME_UNKNOWN', message, 'unknown');
        }
        this.setTabState(target.tabId, 'idle');
        throw browserExecutionError('PLAYWRIGHT_MCP_TOOL_ERROR', message, 'failed');
      }

      this.setTabState(target.tabId, 'idle');
      let liveRevision = target.pageRevision;
      try {
        liveRevision = this.options.tabs.get(target.tabId).revision;
      } catch {
        // Tab may have navigated or closed right at completion.
      }

      const rawContent = Array.isArray((rawResult as { content?: unknown }).content)
        ? ((rawResult as { content: Array<Record<string, unknown>> }).content)
        : [];
      const structuredContent = (rawResult as { structuredContent?: unknown }).structuredContent;
      const normalized = normalizePlaywrightMcpOutput(name, rawContent, structuredContent);

      return {
        source: 'official_playwright_mcp',
        tool: name,
        runId: target.runId,
        profileId: target.profileId,
        tabId: target.tabId,
        pageRevision: liveRevision,
        executionState: 'completed',
        content: normalized.content,
        contentHash: normalized.contentHash,
        ...(normalized.playwrightOutputs.length ? { playwrightOutputs: normalized.playwrightOutputs } : {}),
        ...(this.options.outputDir ? { outputDir: this.options.outputDir } : {}),
        ...(structuredContent !== undefined ? { structuredContent } : {}),
      };
    } catch (error) {
      settled = true;
      const errObj = error as Partial<BrowserExecutionError>;
      if (errObj?.phase) {
        throw error;
      }
      if (errObj && errObj.executionStarted === false) {
        this.setTabState(target.tabId, 'idle');
        throw Object.assign(error as Error, { phase: 'not_started' as BrowserExecutionPhase, executionState: 'not_started' as BrowserExecutionPhase });
      }
      if (signal.aborted || isAbortError(error) || isTransportOrCloseError(error) || page.isClosed() || (browserRef && !browserRef.isConnected())) {
        const safeMsg = `官方 Playwright MCP 操作已开始但状态不确定，禁止自动重试: ${this.sanitizeError(error)}`;
        if (page.isClosed()) {
          this.invalidateTab(target.tabId, { clearQuarantine: true });
        } else if (!isReadonlyObs || signal.aborted || (browserRef && !browserRef.isConnected())) {
          this.markTabOutcomeUnknown(target.tabId, target.runId, name, safeMsg, lease.startedAt);
        } else {
          this.setTabState(target.tabId, 'idle');
        }
        this.sessions.delete(session.key);
        void this.closeSession(session);
        throw browserExecutionError('EXECUTION_OUTCOME_UNKNOWN', safeMsg, 'unknown');
      }
      this.setTabState(target.tabId, 'idle');
      throw browserExecutionError(
        'PLAYWRIGHT_MCP_EXECUTION_FAILED',
        this.sanitizeError(error),
        'failed',
      );
    } finally {
      this.activeLeases.delete(leaseKey);
      if (onAbort) signal.removeEventListener('abort', onAbort);
      if (onPageClose) page.off('close', onPageClose);
      if (onBrowserDisconnect && browserRef) browserRef.off('disconnected', onBrowserDisconnect);
    }
  }

  /**
   * Releases per-run MCP sessions and temporary run output directory without ever closing
   * user Electron tabs, clearing persistent logins, or prematurely lifting tab quarantine.
   */
  async release(runId: string): Promise<void> {
    this.releasingRuns.add(runId);
    try {
      const keys = this.runSessions.get(runId);
      this.runSessions.delete(runId);
      if (keys) {
        const closing: Promise<void>[] = [];
        for (const key of keys) {
          const session = this.sessions.get(key);
          this.sessions.delete(key);
          if (session) {
            closing.push(this.closeSession(session));
          }
        }
        await Promise.all(closing);
      }

      // Clean up per-run temporary output directory once no active leases remain for this run.
      const hasActiveRunLease = [...this.activeLeases.values()].some((l) => l.runId === runId);
      if (!hasActiveRunLease) {
        await rm(this.getRunOutputDir(runId), { recursive: true, force: true }).catch(() => {});
      }

      if (this.disconnectWhenIdle && this.runSessions.size === 0 && this.activeLeases.size === 0 && !this.connecting && this.browser) {
        const b = this.browser;
        this.browser = null;
        this.pageBindings.clear();
        await b.close().catch(() => {});
      }
    } finally {
      this.releasingRuns.delete(runId);
    }
  }

  async dispose(): Promise<void> {
    this.disposed = true;
    this._status = 'disposed';
    const runIdsToClean = new Set<string>([...this.runSessions.keys()]);
    const closing = [...this.sessions.values()].map((s) => this.closeSession(s));
    this.sessions.clear();
    this.runSessions.clear();
    this.activeLeases.clear();
    this.pageBindings.clear();
    this.quarantinedTabs.clear();
    this.tabStates.clear();
    await Promise.all(closing);
    for (const runId of runIdsToClean) {
      await rm(this.getRunOutputDir(runId), { recursive: true, force: true }).catch(() => {});
    }
    if (this.browser) {
      const b = this.browser;
      this.browser = null;
      await b.close().catch(() => {});
    }
    if (this.ownsCdpBridge && this.cdpBridge) {
      await this.cdpBridge.dispose().catch(() => {});
    }
  }
}
