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
  type ToolCapabilities,
} from './tool-capabilities.js';
import { inspectPageTargets } from './browser-inspect.js';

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
  invocationStatus?: 'failed' | 'unknown';
  effectCertainty?: 'certain' | 'not_applied' | 'unknown';
  rolledBack?: boolean;
  trustedReadOnly?: boolean;
  readOnlyProbeReason?: string;
  diagnosticStage?: string;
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
      if (
        (toolName === 'browser_evaluate' || toolName === 'browser_take_screenshot')
        && /^### Result\b/m.test(text)
      ) {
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

const SCREENSHOT_FALLBACK_STAGES = new Set([
  'post_fonts_render_timeout',
  'waiting_for_animations',
  'waiting_for_fonts',
  'timeout',
]);

/**
 * Falls back to CDP Page.captureScreenshot when Playwright's page.screenshot hangs on
 * font/animation/paint stability checks (e.g. post_fonts_render_timeout on animated canvases).
 */
export async function captureScreenshotFallbackViaCdp(
  page: Page,
  args: Record<string, unknown>,
  diagStage: string,
): Promise<{ content: Array<Record<string, unknown>> } | null> {
  if (page.isClosed()) return null;
  const format = args.type === 'jpeg' ? 'jpeg' : 'png';
  const mimeType = format === 'jpeg' ? 'image/jpeg' : 'image/png';
  const cdp = await page.context().newCDPSession(page);
  try {
    const params: Record<string, unknown> = { format };
    if (args.fullPage === true) {
      params.captureBeyondViewport = true;
    }
    const res = (await cdp.send('Page.captureScreenshot' as any, params)) as { data?: string };
    if (!res || typeof res.data !== 'string' || !res.data) return null;
    return {
      content: [
        {
          type: 'text',
          text: JSON.stringify({
            fallback: 'cdp_captureScreenshot',
            reason: diagStage,
          }),
        },
        {
          type: 'image',
          data: res.data,
          mimeType,
        },
      ],
    };
  } finally {
    await cdp.detach().catch(() => {});
  }
}

export interface EvaluateReadOnlyProbeResult {
  trustedReadOnly: boolean;
  reason?: string;
  detail?: string;
  probeMs?: number;
  observationMs?: number;
  mutationCount?: number;
}

export interface EvaluateReadOnlyProbe {
  verifyReadOnly: () => Promise<EvaluateReadOnlyProbeResult>;
  dispose: () => Promise<void>;
}

const EVAL_RO_PRE_PROBE_EXPR = `(() => {
  try {
    const MAX_FORMS = 2500;
    const MAX_CANVASES = 64;
    const fnv1a = (bytes) => {
      let h = 2166136261 >>> 0;
      for (let i = 0; i < bytes.length; i++) {
        h ^= bytes[i];
        h = Math.imul(h, 16777619) >>> 0;
      }
      return h.toString(16);
    };
    let offCanvas = null;
    let offCtx = null;
    const snapDoc = (doc) => {
      let unreadable = false;
      let reason = '';
      const forms = doc.querySelectorAll('input,textarea,select');
      if (forms.length > MAX_FORMS) return { unreadable: true, reason: 'too_many_forms' };
      const formParts = [];
      for (let i = 0; i < forms.length; i++) {
        const el = forms[i];
        formParts.push(
          el.tagName + ':' + (el.type || '') + ':' + String(el.value || '') + ':' +
          (el.checked ? '1' : '0') + ':' + (typeof el.selectedIndex === 'number' ? el.selectedIndex : -1)
        );
      }
      let styleSig = String(doc.styleSheets ? doc.styleSheets.length : 0);
      if (doc.styleSheets) {
        for (let i = 0; i < doc.styleSheets.length; i++) {
          try { styleSig += ',' + doc.styleSheets[i].cssRules.length; } catch { styleSig += ',x'; }
        }
      }
      styleSig += '|a:' + (doc.adoptedStyleSheets ? doc.adoptedStyleSheets.length : 0);
      const canvases = doc.querySelectorAll('canvas');
      if (canvases.length > MAX_CANVASES) return { unreadable: true, reason: 'too_many_canvases' };
      const canvasParts = [];
      for (let i = 0; i < canvases.length; i++) {
        const c = canvases[i];
        const w = c.width | 0, h = c.height | 0;
        if (w <= 0 || h <= 0) {
          canvasParts.push(w + 'x' + h + ':0');
          continue;
        }
        try {
          if (!offCanvas) {
            offCanvas = doc.createElement('canvas');
            offCanvas.width = 32;
            offCanvas.height = 32;
            offCtx = offCanvas.getContext('2d', { willReadFrequently: true });
          }
          if (!offCtx) { unreadable = true; reason = 'no_2d_ctx'; break; }
          offCtx.clearRect(0, 0, 32, 32);
          offCtx.drawImage(c, 0, 0, 32, 32);
          const data = offCtx.getImageData(0, 0, 32, 32).data;
          canvasParts.push(w + 'x' + h + ':' + fnv1a(data));
        } catch {
          unreadable = true;
          reason = 'unreadable_canvas';
          break;
        }
      }
      return {
        unreadable,
        reason,
        sig: JSON.stringify({
          href: String(doc.location ? doc.location.href : ''),
          title: String(doc.title || ''),
          forms: formParts,
          styles: styleSig,
          canvases: canvasParts,
        }),
      };
    };
    const storageSig = (store) => {
      try {
        const parts = [];
        for (let i = 0; i < store.length; i++) {
          const k = store.key(i);
          const v = k !== null ? store.getItem(k) : '';
          parts.push(String(k) + '=' + String(v || '').length + ':' + fnv1a(new TextEncoder().encode(String(v || ''))));
        }
        parts.sort();
        return parts.join('|');
      } catch {
        return 'denied';
      }
    };
    const collectDocs = () => {
      const docs = [document];
      const frames = document.querySelectorAll('iframe');
      for (let i = 0; i < frames.length; i++) {
        try {
          if (frames[i].contentDocument) docs.push(frames[i].contentDocument);
        } catch {}
      }
      return docs;
    };
    const takeSnapshot = () => {
      const docs = collectDocs();
      const docSigs = [];
      for (let i = 0; i < docs.length; i++) {
        const s = snapDoc(docs[i]);
        if (s.unreadable) return { unreadable: true, reason: s.reason || 'unreadable_doc', sig: '' };
        docSigs.push(s.sig);
      }
      return {
        unreadable: false,
        reason: '',
        sig: JSON.stringify({
          scroll: (window.scrollX | 0) + ',' + (window.scrollY | 0),
          ls: storageSig(window.localStorage),
          ss: storageSig(window.sessionStorage),
          docs: docSigs,
        }),
      };
    };
    const state = { mutations: 0, firstMutation: '', observers: [], takeSnapshot, before: null, unreadable: false, reason: '' };
    const recordMutations = (records) => {
      if (!records || !records.length) return;
      state.mutations += records.length;
      if (!state.firstMutation) {
        const rec = records[0];
        const tag = rec && rec.target && rec.target.nodeName ? String(rec.target.nodeName) : '';
        const attr = rec && rec.attributeName ? ('.' + String(rec.attributeName)) : '';
        state.firstMutation = String(rec && rec.type ? rec.type : 'mutation') + (tag ? (':' + tag + attr) : '');
      }
    };
    const before = takeSnapshot();
    state.before = before.sig;
    state.unreadable = before.unreadable;
    state.reason = before.reason;
    if (!state.unreadable) {
      const docs = collectDocs();
      for (let i = 0; i < docs.length; i++) {
        const obs = new MutationObserver(recordMutations);
        obs.observe(docs[i], { subtree: true, childList: true, attributes: true, characterData: true });
        state.observers.push(obs);
      }
    }
    state.recordMutations = recordMutations;
    globalThis.__dvRoProbe = state;
    return { ok: true, unreadable: state.unreadable, reason: state.reason };
  } catch {
    return { ok: false, unreadable: true, reason: 'pre_probe_exception' };
  }
})()`;

const EVAL_RO_POST_PROBE_EXPR = `(async () => {
  const state = globalThis.__dvRoProbe;
  delete globalThis.__dvRoProbe;
  if (!state) return { ok: false, trustedReadOnly: false, reason: 'missing_state' };
  try {
    // Flush microtasks (e.g. Vue nextTick / Promise callbacks) and one zero-delay macrotask turn
    // without waiting an extra requestAnimationFrame (16-60ms) that picks up unrelated background SPA ticks.
    await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < state.observers.length; i++) {
      const obs = state.observers[i];
      try {
        const pending = obs.takeRecords();
        if (typeof state.recordMutations === 'function') state.recordMutations(pending);
        else state.mutations += pending.length;
      } catch {}
      try { obs.disconnect(); } catch {}
    }
    if (state.unreadable) {
      return { ok: true, trustedReadOnly: false, reason: state.reason || 'unreadable_pre' };
    }
    if (state.mutations > 0) {
      return { ok: true, trustedReadOnly: false, reason: 'dom_mutated', detail: state.firstMutation || undefined, mutationCount: state.mutations };
    }
    const after = state.takeSnapshot();
    if (after.unreadable) {
      return { ok: true, trustedReadOnly: false, reason: after.reason || 'unreadable_post' };
    }
    if (after.sig !== state.before) {
      return { ok: true, trustedReadOnly: false, reason: 'snapshot_changed' };
    }
    return { ok: true, trustedReadOnly: true };
  } catch {
    for (let i = 0; i < (state.observers || []).length; i++) {
      try { state.observers[i].disconnect(); } catch {}
    }
    return { ok: false, trustedReadOnly: false, reason: 'post_probe_exception' };
  }
})()`;

/**
 * Installs a fail-closed, tamper-resistant CDP Isolated World probe around browser_evaluate.
 * Only when the probe confirms zero DOM mutations, identical form/style/storage/canvas/URL
 * snapshots, and no unreadable canvases will verifyReadOnly() resolve to { trustedReadOnly: true }.
 */
export async function createEvaluateReadOnlyProbe(page: Page): Promise<EvaluateReadOnlyProbe> {
  const startedAt = Date.now();
  const makeDegradedProbe = (reason: string): EvaluateReadOnlyProbe => {
    const preMs = Math.max(0, Date.now() - startedAt);
    return {
      verifyReadOnly: async () => ({ trustedReadOnly: false, reason, probeMs: preMs }),
      dispose: async () => {},
    };
  };
  if (page.isClosed()) return makeDegradedProbe('page_closed');
  const ctx = typeof page.context === 'function' ? page.context() : null;
  if (!ctx || typeof ctx.newCDPSession !== 'function') return makeDegradedProbe('no_cdp_session');

  let cdp: Awaited<ReturnType<typeof ctx.newCDPSession>> | null = null;
  let disposed = false;
  const dispose = async () => {
    if (disposed) return;
    disposed = true;
    const session = cdp;
    cdp = null;
    if (session) {
      await session.detach().catch(() => {});
    }
  };

  try {
    let preTimer: ReturnType<typeof setTimeout> | undefined;
    const sessionPromise = ctx.newCDPSession(page).then((s) => {
      if (disposed) {
        void s.detach().catch(() => {});
        return null;
      }
      cdp = s;
      return s;
    });
    const preTimeout = new Promise<'__PRE_TIMEOUT__'>((resolve) => {
      preTimer = setTimeout(() => resolve('__PRE_TIMEOUT__'), 500);
    });
    const sessionOrTimeout = await Promise.race([sessionPromise, preTimeout]);
    if (preTimer) clearTimeout(preTimer);
    if (sessionOrTimeout === '__PRE_TIMEOUT__') {
      await dispose();
      return makeDegradedProbe('pre_probe_timeout');
    }
    if (!sessionOrTimeout) {
      await dispose();
      return makeDegradedProbe('no_cdp_session');
    }

    const tree = (await sessionOrTimeout.send('Page.getFrameTree' as any)) as { frameTree?: { frame?: { id?: string } } };
    const frameId = tree?.frameTree?.frame?.id;
    if (!frameId) {
      await dispose();
      return makeDegradedProbe('no_frame');
    }
    const world = (await sessionOrTimeout.send('Page.createIsolatedWorld' as any, {
      frameId,
      worldName: '__dv_agent_ro_probe__',
    })) as { executionContextId?: number };
    const contextId = world?.executionContextId;
    if (typeof contextId !== 'number') {
      await dispose();
      return makeDegradedProbe('no_isolated_world');
    }
    const pre = (await sessionOrTimeout.send('Runtime.evaluate' as any, {
      contextId,
      expression: EVAL_RO_PRE_PROBE_EXPR,
      returnByValue: true,
    })) as { result?: { value?: { ok?: boolean; unreadable?: boolean; reason?: string } } };
    if (!pre?.result?.value?.ok || pre.result.value.unreadable) {
      const reason = pre?.result?.value?.reason || (pre?.result?.value?.unreadable ? 'snapshot_unreadable' : 'pre_probe_failed');
      await dispose();
      return makeDegradedProbe(reason);
    }

    const verifyReadOnly = async (): Promise<EvaluateReadOnlyProbeResult> => {
      const verifyStart = Date.now();
      if (disposed) return { trustedReadOnly: false, reason: 'probe_disposed', probeMs: 0 };
      if (page.isClosed()) {
        await dispose();
        return { trustedReadOnly: false, reason: 'page_closed', probeMs: Math.max(0, Date.now() - verifyStart) };
      }
      const activeCdp = cdp;
      if (!activeCdp) {
        await dispose();
        return { trustedReadOnly: false, reason: 'no_cdp_session', probeMs: Math.max(0, Date.now() - verifyStart) };
      }
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        const evalPromise = activeCdp.send('Runtime.evaluate' as any, {
          contextId,
          expression: EVAL_RO_POST_PROBE_EXPR,
          awaitPromise: true,
          returnByValue: true,
        }) as Promise<{ result?: { value?: { ok?: boolean; trustedReadOnly?: boolean; reason?: string; detail?: string; mutationCount?: number } } }>;
        const timeoutPromise = new Promise<null>((resolve) => {
          timer = setTimeout(() => resolve(null), 250);
        });
        const post = await Promise.race([evalPromise, timeoutPromise]);
        const elapsed = Math.max(0, Date.now() - verifyStart);
        const observationMs = Math.max(elapsed, Date.now() - startedAt);
        if (!post) return { trustedReadOnly: false, reason: 'timeout', probeMs: elapsed, observationMs };
        if (post.result?.value?.ok && post.result.value.trustedReadOnly === true) {
          return { trustedReadOnly: true, probeMs: elapsed, observationMs, mutationCount: 0 };
        }
        return {
          trustedReadOnly: false,
          reason: post.result?.value?.reason || 'probe_not_readonly',
          ...(post.result?.value?.detail ? { detail: post.result.value.detail } : {}),
          ...(typeof post.result?.value?.mutationCount === 'number' ? { mutationCount: post.result.value.mutationCount } : {}),
          probeMs: elapsed,
          observationMs,
        };
      } catch {
        const elapsed = Math.max(0, Date.now() - verifyStart);
        return { trustedReadOnly: false, reason: 'cdp_error', probeMs: elapsed, observationMs: Math.max(elapsed, Date.now() - startedAt) };
      } finally {
        if (timer) clearTimeout(timer);
        await dispose();
      }
    };
    return { verifyReadOnly, dispose };
  } catch {
    await dispose();
    return makeDegradedProbe('pre_probe_exception');
  }
}

export function classifyPlaywrightFailureStage(
  message: string,
  options: { aborted?: boolean; pageClosed?: boolean; disconnected?: boolean } = {},
): string {
  if (options.aborted) return 'cancelled';
  const lower = String(message || '').toLowerCase();
  if (options.pageClosed || lower.includes('target closed') || lower.includes('has been closed')) {
    return 'page_closed';
  }
  if (options.disconnected || lower.includes('session closed') || lower.includes('transport closed') || lower.includes('connection closed')) {
    return 'disconnected';
  }
  if (lower.includes('waiting for fonts')) {
    return lower.includes('fonts loaded') ? 'post_fonts_render_timeout' : 'waiting_for_fonts';
  }
  if (lower.includes('animation') || lower.includes('waiting for element to be stable')) {
    return 'waiting_for_animations';
  }
  if (lower.includes('timeouterror') || lower.includes('timeout') && lower.includes('exceeded')) {
    return 'timeout';
  }
  return 'tool_error';
}

export function browserExecutionError(
  code: string,
  message: string,
  phase: BrowserExecutionPhase,
  diagnosticStage?: string,
  extra?: {
    invocationStatus?: 'failed' | 'unknown';
    effectCertainty?: 'certain' | 'not_applied' | 'unknown';
    rolledBack?: boolean;
    trustedReadOnly?: boolean;
    readOnlyProbeReason?: string;
  },
): BrowserExecutionError {
  const defaultInvocationStatus: 'failed' | 'unknown' = phase === 'unknown' ? 'unknown' : 'failed';
  const defaultCertainty: 'certain' | 'not_applied' | 'unknown' | undefined =
    phase === 'not_started' ? 'not_applied' : phase === 'unknown' ? 'unknown' : undefined;
  return Object.assign(new Error(redactCdpCredentials(message)), {
    code,
    phase,
    executionState: phase,
    executionStarted: phase !== 'not_started',
    invocationStatus: extra?.invocationStatus ?? defaultInvocationStatus,
    ...((extra?.effectCertainty ?? defaultCertainty) ? { effectCertainty: extra?.effectCertainty ?? defaultCertainty } : {}),
    ...(extra?.rolledBack !== undefined ? { rolledBack: extra.rolledBack } : {}),
    ...(extra?.trustedReadOnly !== undefined ? { trustedReadOnly: extra.trustedReadOnly } : {}),
    ...(extra?.readOnlyProbeReason ? { readOnlyProbeReason: extra.readOnlyProbeReason } : {}),
    ...(diagnosticStage ? { diagnosticStage } : {}),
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

function isReadonlyBrowserObservationCall(name: string, args: unknown): boolean {
  const caps = getBrowserToolCapabilities(name);
  if (caps.access === 'read' && !caps.mutatesPage) return true;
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
  private cdpScreenshotCache = new Map<string, { revision: number; expiresAt: number }>();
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
      timeouts: {
        action: 15_000,
        ...this.options.mcpConfig?.timeouts,
      },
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
              let description = item.description;
              let inputSchema = (item.inputSchema ?? { type: 'object', properties: {} }) as Record<string, unknown>;
              if (item.name === 'browser_evaluate') {
                const baseProps =
                  inputSchema.properties && typeof inputSchema.properties === 'object'
                    ? (inputSchema.properties as Record<string, unknown>)
                    : {};
                inputSchema = {
                  ...inputSchema,
                  properties: {
                    ...baseProps,
                    files: {
                      type: 'array',
                      maxItems: 8,
                      description:
                        '可选：将受控图片或本地文件安全注入为标准浏览器 File 对象字典，传给 function(files)（或传入 ref 时 function(element, files)）后立即释放。适用于页面 JS 文件上传接口。',
                      items: {
                        type: 'object',
                        required: ['key', 'source'],
                        additionalProperties: false,
                        properties: {
                          key: { type: 'string', description: '脚本入参 files 对象中的键名（如 "bg"、"badge1"）' },
                          filename: { type: 'string', description: '可选：覆盖注入 File 的文件名' },
                          source: {
                            type: 'object',
                            required: ['type'],
                            additionalProperties: false,
                            properties: {
                              type: { type: 'string', enum: ['imageRef', 'file', 'artifact'] },
                              id: { type: 'string', description: 'type=imageRef 时的已加载图片或附件 ID' },
                              path: { type: 'string', description: 'type=file 时的本地绝对路径（由受控工具或本地下载返回，需用户授权）' },
                              name: { type: 'string', description: 'type=artifact 时的工作区产物相对路径' },
                            },
                          },
                        },
                      },
                    },
                  },
                };
                description = `${description || 'Evaluate JavaScript expression on page or element'}；支持可选 files 参数将 imageRef / 本地文件 / 工作区产物安全注入为标准浏览器 File 对象传给 function(files)`
              }
              all.push({
                name: item.name,
                description,
                inputSchema,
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
    if (name === 'browser_inspect') return true;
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
    for (const key of [...this.cdpScreenshotCache.keys()]) {
      if (key.startsWith(`${tabId}::`)) {
        this.cdpScreenshotCache.delete(key);
      }
    }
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

    if (name === 'browser_inspect') {
      try {
        const inspected = await inspectPageTargets(page, args ?? {}, {
          tabId: target.tabId,
          pageRevision: target.pageRevision,
        });
        const textPayload = JSON.stringify(inspected);
        const contentHash = createHash('sha256').update(textPayload).digest('hex');
        return {
          source: 'official_playwright_mcp',
          tool: 'browser_inspect',
          runId: target.runId,
          profileId: target.profileId,
          tabId: target.tabId,
          pageRevision: target.pageRevision,
          executionState: 'completed',
          content: [{ type: 'text', text: textPayload }],
          contentHash,
          structuredContent: inspected,
        };
      } catch (err) {
        if ((err as Partial<BrowserExecutionError>)?.phase) throw err;
        throw browserExecutionError(
          'INSPECT_FAILED',
          `browser_inspect 执行失败: ${this.sanitizeError(err)}`,
          'failed',
          'tool_error',
          { effectCertainty: 'not_applied', trustedReadOnly: true },
        );
      }
    }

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

    let liveRevisionBefore = target.pageRevision;
    try {
      liveRevisionBefore = this.options.tabs.get(target.tabId).revision;
    } catch {
      // Tab may not be in options.tabs in minimal unit tests.
    }

    let cdpCacheKey: string | null = null;
    if (
      name === 'browser_take_screenshot' &&
      !rawArgs.element &&
      !rawArgs.ref &&
      (rawArgs.type === undefined || rawArgs.type === 'png' || rawArgs.type === 'jpeg')
    ) {
      let scaleCompatible = rawArgs.scale !== 'css';
      if (!scaleCompatible && typeof page.evaluate === 'function') {
        const dpr = await page.evaluate(() => window.devicePixelRatio || 1).catch(() => 1);
        scaleCompatible = dpr === 1;
      }
      if (scaleCompatible) {
        const scopeKey = rawArgs.fullPage === true ? 'full' : 'viewport';
        const scaleKey = rawArgs.scale === 'css' ? 'css' : 'device';
        const fmtKey = rawArgs.type === 'jpeg' ? 'jpeg' : 'png';
        cdpCacheKey = `${target.tabId}::${scopeKey}::${scaleKey}::${fmtKey}`;
      }
    }

    const probeController = new AbortController();
    const onParentAbortForProbe = () => probeController.abort();
    signal.addEventListener('abort', onParentAbortForProbe, { once: true });

    const evalReadOnlyProbe: EvaluateReadOnlyProbe | null =
      name === 'browser_evaluate'
        ? signal.aborted
          ? { verifyReadOnly: async () => ({ trustedReadOnly: false, reason: 'cancelled', probeMs: 0 }), dispose: async () => {} }
          : await createEvaluateReadOnlyProbe(page)
        : null;

    const callPromise = (async () => {
      if (cdpCacheKey) {
        const cachedCdp = this.cdpScreenshotCache.get(cdpCacheKey);
        if (cachedCdp && cachedCdp.revision === liveRevisionBefore && cachedCdp.expiresAt > Date.now()) {
          const fast = await captureScreenshotFallbackViaCdp(page, forwardedArgs, 'cached_cdp_fallback').catch(() => null);
          if (fast) return fast;
          this.cdpScreenshotCache.delete(cdpCacheKey);
        } else if (cachedCdp) {
          this.cdpScreenshotCache.delete(cdpCacheKey);
        }
      }

      const mcpCall = session.client.callTool(
        { name, arguments: forwardedArgs },
        undefined,
        { signal: probeController.signal },
      );

      if (!cdpCacheKey) {
        return mcpCall;
      }

      let probeTimer: ReturnType<typeof setTimeout> | undefined;
      const probeTimeout = new Promise<'__PROBE_TIMEOUT__'>((resolve) => {
        probeTimer = setTimeout(() => {
          resolve('__PROBE_TIMEOUT__');
        }, 3_000);
      });

      const outcome = await Promise.race([mcpCall, probeTimeout]);
      if (probeTimer) clearTimeout(probeTimer);
      if (outcome !== '__PROBE_TIMEOUT__') {
        return outcome;
      }
      // Probe timed out after 3s on font/animation stability: abort stalled MCP call, reset session, and capture via CDP.
      probeController.abort();
      void mcpCall.catch(() => {});
      this.sessions.delete(session.key);
      void this.closeSession(session);
      if (signal.aborted || page.isClosed()) {
        throw browserExecutionError('ABORTED', '截图已取消或页面已关闭', 'failed', 'cancelled');
      }
      const fallback = await captureScreenshotFallbackViaCdp(page, forwardedArgs, 'probe_timeout_3000ms').catch(() => null);
      if (fallback) {
        this.cdpScreenshotCache.set(cdpCacheKey, {
          revision: liveRevisionBefore,
          expiresAt: Date.now() + 60_000,
        });
        return fallback;
      }
      throw browserExecutionError('PLAYWRIGHT_MCP_TOOL_ERROR', 'Timeout 3000ms exceeded during screenshot probe', 'failed', 'timeout');
    })();

    const isReadonlyObs = isReadonlyBrowserObservationCall(name, args);

    const raceFailure = new Promise<never>((_resolve, reject) => {
      const failFailure = (
        code: string,
        message: string,
        shouldQuarantine: boolean,
        isAbort = false,
        phase: BrowserExecutionPhase = 'unknown',
        diagnosticStage?: string,
      ) => {
        if (settled) return;
        settled = true;
        lease.phase = phase;
        if (isAbort && shouldQuarantine) {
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
        reject(browserExecutionError(code, message, phase, diagnosticStage));
      };
      onAbort = () => {
        if (isReadonlyObs) {
          failFailure('ABORTED', '只读页面观测已取消', false, true, 'failed', 'cancelled');
        } else {
          failFailure('EXECUTION_ABORTED_UNKNOWN', '操作已开始后被取消，页面执行结果未知，禁止自动重试', true, true, 'unknown', 'cancelled');
        }
      };
      onPageClose = () => {
        this.invalidateTab(target.tabId, { clearQuarantine: true });
        if (isReadonlyObs) {
          failFailure('TAB_CLOSED', '观测期间目标标签页已关闭', false, false, 'failed', 'page_closed');
        } else {
          failFailure('EXECUTION_PAGE_CLOSED_UNKNOWN', '操作已开始后目标标签页关闭，执行结果未知，禁止自动重试', false, false, 'unknown', 'page_closed');
        }
      };
      onBrowserDisconnect = () => {
        this.pageBindings.clear();
        if (isReadonlyObs) {
          failFailure('PLAYWRIGHT_MCP_EXECUTION_FAILED', '只读页面观测期间 Playwright MCP 连接断开', false, false, 'failed', 'disconnected');
        } else {
          failFailure('EXECUTION_DISCONNECTED_UNKNOWN', '操作已开始后 Playwright MCP 连接断开，执行结果未知，禁止自动重试', true, false, 'unknown', 'disconnected');
        }
      };
      signal.addEventListener('abort', onAbort, { once: true });
      page.once('close', onPageClose);
      browserRef?.once('disconnected', onBrowserDisconnect);
    });

    try {
      let rawResult: unknown = await Promise.race([callPromise, raceFailure]);
      settled = true;

      if ((rawResult as { isError?: boolean })?.isError) {
        const message = this.sanitizeError(extractMcpErrorText((rawResult as { content?: unknown }).content));
        if (isTransportOrCloseError(message)) {
          const diagStage = classifyPlaywrightFailureStage(message, {
            pageClosed: page.isClosed(),
            disconnected: !page.isClosed(),
          });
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
            throw browserExecutionError('PLAYWRIGHT_MCP_TOOL_ERROR', message, 'failed', diagStage);
          }
          throw browserExecutionError('EXECUTION_OUTCOME_UNKNOWN', message, 'unknown', diagStage);
        }
        this.setTabState(target.tabId, 'idle');
        const diagStage = classifyPlaywrightFailureStage(message);
        if (
          name === 'browser_take_screenshot' &&
          !signal.aborted &&
          !page.isClosed() &&
          SCREENSHOT_FALLBACK_STAGES.has(diagStage)
        ) {
          const fallback = await captureScreenshotFallbackViaCdp(page, args, diagStage).catch(() => null);
          if (fallback) {
            if (cdpCacheKey) {
              this.cdpScreenshotCache.set(cdpCacheKey, {
                revision: liveRevisionBefore,
                expiresAt: Date.now() + 60_000,
              });
            }
            rawResult = fallback;
          } else {
            throw browserExecutionError('PLAYWRIGHT_MCP_TOOL_ERROR', message, 'failed', diagStage, {
              invocationStatus: 'failed',
              effectCertainty: 'not_applied',
            });
          }
        } else {
          let errCertainty: 'not_applied' | 'unknown' = isReadonlyObs ? 'not_applied' : 'unknown';
          let errTrustedRo: boolean | undefined;
          let errProbeReason: string | undefined;
          if (name === 'browser_evaluate' && evalReadOnlyProbe) {
            if (!signal.aborted && !page.isClosed()) {
              const probeRes = await evalReadOnlyProbe
                .verifyReadOnly()
                .catch(() => ({ trustedReadOnly: false, reason: 'verify_error', probeMs: 0 }));
              if (probeRes.trustedReadOnly === true) {
                errCertainty = 'not_applied';
                errTrustedRo = true;
              } else {
                errCertainty = 'unknown';
                errProbeReason = probeRes.reason || 'probe_not_readonly';
              }
            } else {
              await evalReadOnlyProbe.dispose().catch(() => {});
              errCertainty = 'unknown';
            }
          }
          throw browserExecutionError('PLAYWRIGHT_MCP_TOOL_ERROR', message, 'failed', diagStage, {
            invocationStatus: 'failed',
            effectCertainty: errCertainty,
            ...(errTrustedRo !== undefined ? { trustedReadOnly: errTrustedRo } : {}),
            ...(errProbeReason ? { readOnlyProbeReason: errProbeReason } : {}),
          });
        }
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

      let roProbeResult: EvaluateReadOnlyProbeResult = { trustedReadOnly: false, probeMs: 0 };
      if (name === 'browser_evaluate' && evalReadOnlyProbe) {
        if (signal.aborted) {
          roProbeResult = { trustedReadOnly: false, reason: 'cancelled', probeMs: 0 };
          await evalReadOnlyProbe.dispose().catch(() => {});
        } else if (page.isClosed()) {
          roProbeResult = { trustedReadOnly: false, reason: 'page_closed', probeMs: 0 };
          await evalReadOnlyProbe.dispose().catch(() => {});
        } else if (liveRevision !== liveRevisionBefore) {
          roProbeResult = { trustedReadOnly: false, reason: 'revision_changed', probeMs: 0 };
          await evalReadOnlyProbe.dispose().catch(() => {});
        } else {
          roProbeResult = await evalReadOnlyProbe
            .verifyReadOnly()
            .catch(() => ({ trustedReadOnly: false, reason: 'verify_error', probeMs: 0 }));
        }
      }
      const trustedReadOnly = roProbeResult.trustedReadOnly === true;
      const sanitizedStructured =
        structuredContent && typeof structuredContent === 'object' && !Array.isArray(structuredContent)
          ? (() => {
              const copy = { ...(structuredContent as Record<string, unknown>) };
              delete copy.trustedReadOnly;
              delete copy.readOnlyProbeReason;
              delete copy.readOnlyProbeDetail;
              delete copy.readOnlyProbeMs;
              delete copy.readOnlyProbeObservationMs;
              delete copy.readOnlyProbeMutationCount;
              return copy;
            })()
          : structuredContent;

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
        ...(name === 'browser_evaluate' ? { readOnlyProbeMs: Math.max(0, Number(roProbeResult.probeMs ?? 0)) } : {}),
        ...(name === 'browser_evaluate' && typeof roProbeResult.observationMs === 'number'
          ? { readOnlyProbeObservationMs: Math.max(0, roProbeResult.observationMs) }
          : {}),
        ...(name === 'browser_evaluate' && typeof roProbeResult.mutationCount === 'number'
          ? { readOnlyProbeMutationCount: Math.max(0, roProbeResult.mutationCount) }
          : {}),
        ...(name === 'browser_evaluate' && roProbeResult.detail
          ? { readOnlyProbeDetail: String(roProbeResult.detail).slice(0, 120) }
          : {}),
        ...(trustedReadOnly ? { trustedReadOnly: true } : {}),
        ...(!trustedReadOnly && name === 'browser_evaluate'
          ? { readOnlyProbeReason: roProbeResult.reason || 'probe_not_readonly' }
          : {}),
        ...(normalized.playwrightOutputs.length ? { playwrightOutputs: normalized.playwrightOutputs } : {}),
        ...(this.options.outputDir ? { outputDir: this.options.outputDir } : {}),
        ...(sanitizedStructured !== undefined ? { structuredContent: sanitizedStructured } : {}),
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
        } else if (!isReadonlyObs) {
          this.markTabOutcomeUnknown(target.tabId, target.runId, name, safeMsg, lease.startedAt);
        } else {
          this.setTabState(target.tabId, 'idle');
        }
        this.sessions.delete(session.key);
        void this.closeSession(session);
        if (isReadonlyObs) {
          const code = signal.aborted || isAbortError(error)
            ? 'ABORTED'
            : page.isClosed()
              ? 'TAB_CLOSED'
              : 'PLAYWRIGHT_MCP_EXECUTION_FAILED';
          const diagStage = classifyPlaywrightFailureStage(this.sanitizeError(error), {
            aborted: signal.aborted || isAbortError(error),
            pageClosed: page.isClosed(),
            disconnected: Boolean(browserRef && !browserRef.isConnected()),
          });
          throw browserExecutionError(code, this.sanitizeError(error), 'failed', diagStage);
        }
        const unknownCode = signal.aborted || isAbortError(error)
          ? 'EXECUTION_ABORTED_UNKNOWN'
          : page.isClosed()
            ? 'EXECUTION_PAGE_CLOSED_UNKNOWN'
            : browserRef && !browserRef.isConnected()
              ? 'EXECUTION_DISCONNECTED_UNKNOWN'
              : 'EXECUTION_OUTCOME_UNKNOWN';
        const diagStage = classifyPlaywrightFailureStage(safeMsg, {
          aborted: signal.aborted || isAbortError(error),
          pageClosed: page.isClosed(),
          disconnected: Boolean(browserRef && !browserRef.isConnected()),
        });
        throw browserExecutionError(unknownCode, safeMsg, 'unknown', diagStage);
      }
      this.setTabState(target.tabId, 'idle');
      const errMsg = this.sanitizeError(error);
      throw browserExecutionError(
        'PLAYWRIGHT_MCP_EXECUTION_FAILED',
        errMsg,
        'failed',
        classifyPlaywrightFailureStage(errMsg),
      );
    } finally {
      this.activeLeases.delete(leaseKey);
      void evalReadOnlyProbe?.dispose();
      signal.removeEventListener('abort', onParentAbortForProbe);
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
