import { createHash, randomUUID } from 'node:crypto';
import { copyFile, mkdir, readFile, realpath, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';
import type { ArtifactsStore } from './artifacts.js';
import { artifactMimeType } from './artifacts.js';
import type { BrowserTools, BrowserRunContext } from './browser-tools.js';
import type { ChatImages } from './chat-images.js';
import type { ResourceService } from './resource-service.js';
import type { Tabs } from './tabs.js';
import type { BuiltinMcpRegistry } from './builtin-mcp.js';
import { BEARER_TOKEN_RE } from './electron-cdp-bridge.js';
import { createPageKey } from './page-key.js';
import { researchOrigin, researchUrl } from './research-scope.js';
import { classifyHttpResponse } from './web-tools.js';
import {
  browserExecutionError,
  DEFAULT_BLOCKED_OFFICIAL_TOOLS,
  type BrowserCallContext,
  type BrowserExecutionProvider,
  type BrowserTarget,
} from './browser-mcp-host.js';
import {
  browserOperationScopeForTool,
  getBrowserToolCapabilities,
  OFFICIAL_EVAL_TOOLS,
  OFFICIAL_FILE_UPLOAD_TOOLS,
  OFFICIAL_NAVIGATION_TOOLS,
  OFFICIAL_READONLY_TOOLS,
  OFFICIAL_TAB_TOOLS,
  OFFICIAL_WRITE_TOOLS,
  RESEARCH_OFFICIAL_TOOLS,
  type BrowserOperationScope,
} from './tool-capabilities.js';

// Product-level tools handled directly by DesktopHost / BrowserTools (not official Playwright MCP).
const PRODUCT_INDEPENDENT_TOOLS = new Set([
  'web_search',
  'web_fetch',
  'readImage',
]);

// All official @playwright/mcp tools routed exclusively through BrowserMcpHost.
export const OFFICIAL_PLAYWRIGHT_TOOLS = new Set<string>([
  ...OFFICIAL_READONLY_TOOLS,
  ...OFFICIAL_WRITE_TOOLS,
  ...OFFICIAL_EVAL_TOOLS,
  ...OFFICIAL_NAVIGATION_TOOLS,
  ...OFFICIAL_TAB_TOOLS,
]);

export interface BrowserHostContext {
  tabs: Tabs;
  tools: BrowserTools;
  builtinMcp?: BuiltinMcpRegistry;
  images?: ChatImages;
  artifacts?: ArtifactsStore;
  resources?: ResourceService;
  get(runId: string): any;
  assertBrowserAvailable(active: any): void;
  withTabLock<T>(key: string, fn: () => Promise<T>): Promise<T>;
  authorize(runId: string, scope: string, detail: string, options?: { critical?: boolean }): Promise<boolean>;
  authorizeBrowserOperation(runId: string, scope: BrowserOperationScope, detail: string, tabId?: string): Promise<boolean>;
  webPolicy(active: any): Record<string, any>;
  setResearchLock(runId: string, locked: boolean): void;
  claimTab(runId: string, tabId: string): void;
  releaseOwnerIfMatch(tabId: string, runId: string): void;
  closeResearchTab(active: any, workerRunId: string): void;
  pruneSharedGrants(active: any): void;
  assertSharedTabAccess(active: any, tabId: string): void;
  isTabAllowed(active: any, tabId: string): boolean;
  liveTabContext(tabId: string, active: any): any;
  signalFor?(active: any, runId: string): AbortSignal;
  changed(): void;
}

export const BROWSER_HOST_METHODS = new Set([
  'research.preference',
  'research.lock',
  'tab.createIsolated',
  'tab.closeIsolated',
  'tab.state',
  'browser.run',
]);

function extractMcpText(result: any): string {
  if (!result || typeof result !== 'object') return '';
  if (typeof result.text === 'string') return result.text;
  if (!Array.isArray(result.content)) return '';
  return result.content
    .filter((item: any) => item && typeof item === 'object' && item.type === 'text' && typeof item.text === 'string')
    .map((item: any) => item.text)
    .join('\n');
}

function validateSafeOutputFilename(raw: unknown): string {
  if (typeof raw !== 'string' || !raw.trim()) {
    throw browserExecutionError('INVALID_OUTPUT_FILENAME', '输出文件名无效', 'not_started');
  }
  const trimmed = raw.trim();
  if (
    trimmed.includes('\0') ||
    trimmed.includes('..') ||
    trimmed.includes('/') ||
    trimmed.includes('\\') ||
    trimmed.includes(':') ||
    path.isAbsolute(trimmed)
  ) {
    throw browserExecutionError('INVALID_OUTPUT_FILENAME', '禁止使用绝对路径或路径穿越作为输出文件名', 'not_started');
  }
  return trimmed;
}

function validateNavigateUrl(raw: unknown): string {
  if (typeof raw !== 'string' || !raw.trim()) {
    throw browserExecutionError('INVALID_URL', '无效导航地址', 'not_started');
  }
  let parsed: URL;
  try {
    parsed = new URL(raw.trim());
  } catch {
    throw browserExecutionError('INVALID_URL', '无效导航地址格式', 'not_started');
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw browserExecutionError('FORBIDDEN_URL_SCHEME', `安全策略禁止导航到 ${parsed.protocol} 地址`, 'not_started');
  }
  return parsed.href;
}

const SENSITIVE_HEADER_RE = /\b(authorization|cookie|set-cookie|x-api-key|x-auth-token|proxy-authorization)\s*[:=]\s*([^\r\n,;]+)/gi;
const SENSITIVE_KV_RE = /(["']?(?:password|passwd|pwd|secret|access_token|refresh_token|id_token|api_key|apikey|token|session_id|sessionid|otp|verification_code)["']?\s*[:=]\s*)(["']?)([^"'\s,&}\]]+)\2/gi;
const SECRET_TOKEN_RE = /\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_-]{20,})\b/g;
const SENSITIVE_INPUT_FIELD_RE = /\b(?:password|passwd|pwd|passcode|otp|totp|2fa|mfa|captcha|verification[_ -]?code|one[_ -]?time)\b|密码|口令|验证码/i;
const SENSITIVE_PAGE_SIGNAL_RE = /\b(?:type=["']?password["']?|recaptcha|hcaptcha|turnstile|cf-turnstile|two-factor|one-time password)\b|图形验证码|短信验证码|请输入密码/i;

function redactSensitiveText(text: string): string {
  return text
    .replace(SENSITIVE_HEADER_RE, '$1: [REDACTED]')
    .replace(BEARER_TOKEN_RE, 'Bearer [REDACTED]')
    .replace(SECRET_TOKEN_RE, '[REDACTED]')
    .replace(SENSITIVE_KV_RE, '$1$2[REDACTED]$2');
}

/**
 * Blocks automated credential/password/CAPTCHA entry and routes the flow to user handoff.
 */
function assertNotSensitiveCredentialInput(toolName: string, callArgs: Record<string, unknown>): void {
  if (toolName === 'browser_type') {
    const descriptor = `${String(callArgs.element ?? '')} ${String(callArgs.ref ?? '')}`;
    if (SENSITIVE_INPUT_FIELD_RE.test(descriptor)) {
      throw browserExecutionError(
        'HANDOFF_REQUIRED',
        '检测到密码、口令或验证码等敏感输入字段，禁止自动填入，请使用 browser_handoff 交由用户手动完成',
        'not_started',
      );
    }
  }
  if (toolName === 'browser_fill_form' && Array.isArray(callArgs.fields)) {
    for (const field of callArgs.fields) {
      if (!field || typeof field !== 'object') continue;
      const f = field as Record<string, unknown>;
      const type = String(f.type ?? '').toLowerCase();
      const descriptor = `${String(f.name ?? '')} ${String(f.ref ?? '')} ${String(f.label ?? '')}`;
      if (type === 'password' || SENSITIVE_INPUT_FIELD_RE.test(descriptor)) {
        throw browserExecutionError(
          'HANDOFF_REQUIRED',
          '表单包含密码、口令或验证码等敏感字段，禁止自动填入，请使用 browser_handoff 交由用户手动完成',
          'not_started',
        );
      }
    }
  }
}

function redactStructuredValue(value: unknown, depth = 0): unknown {
  if (depth > 8 || value === null || value === undefined) return value;
  if (typeof value === 'string') return redactSensitiveText(value);
  if (Array.isArray(value)) return value.map((item) => redactStructuredValue(item, depth + 1));
  if (typeof value === 'object') {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
      out[k] = redactStructuredValue(v, depth + 1);
    }
    return out;
  }
  return value;
}

/**
 * Uniformly redacts sensitive headers, Bearer tokens, and secret key-value fields
 * across ALL official MCP tool outputs (inline text, content blocks, and structuredContent),
 * and annotates pages containing password/CAPTCHA gates so the agent can trigger user handoff.
 */
function redactSensitiveBrowserOutput(_toolName: string, result: any): void {
  if (!result || typeof result !== 'object') return;
  const rawText = extractMcpText(result);
  if (rawText && SENSITIVE_PAGE_SIGNAL_RE.test(rawText)) {
    result.sensitivePageDetected = true;
    result.handoffRecommended = true;
  }
  if (typeof result.text === 'string') {
    result.text = redactSensitiveText(result.text);
  }
  if (Array.isArray(result.content)) {
    for (const part of result.content) {
      if (part && typeof part === 'object' && part.type === 'text' && typeof part.text === 'string') {
        part.text = redactSensitiveText(part.text);
      }
    }
  }
  if (result.structuredContent !== undefined) {
    result.structuredContent = redactStructuredValue(result.structuredContent);
  }
}

async function resolveContainedRunFile(runOutputDir: string, candidatePathOrName: string): Promise<string> {
  const realRoot = await realpath(runOutputDir);
  const candidate = path.isAbsolute(candidatePathOrName)
    ? candidatePathOrName
    : path.join(realRoot, validateSafeOutputFilename(candidatePathOrName));
  const realCandidate = await realpath(candidate);
  const rel = path.relative(realRoot, realCandidate);
  if (rel.startsWith('..') || path.isAbsolute(rel)) {
    throw browserExecutionError('FORBIDDEN_OUTPUT_PATH', '文件位于受控任务目录之外，已拒绝访问', 'failed');
  }
  return realCandidate;
}

async function redactSavedSnapshotFile(filename: string | undefined, runOutputDir: string | undefined): Promise<void> {
  if (!filename || !runOutputDir) return;
  const fullPath = await resolveContainedRunFile(runOutputDir, filename);
  const raw = await readFile(fullPath, 'utf8');
  const redacted = redactSensitiveText(raw);
  if (redacted !== raw) {
    await writeFile(fullPath, redacted, 'utf8');
  }
}

const EVAL_FILE_KEY_RE = /^[A-Za-z_][A-Za-z0-9_-]{0,63}$/;
const MAX_EVAL_FILES = 16;
const MAX_EVAL_SINGLE_FILE_BYTES = 20 * 1024 * 1024;
const MAX_EVAL_TOTAL_FILE_BYTES = 32 * 1024 * 1024;

function guessEvalMimeType(filename: string, rawMime?: unknown): string {
  if (typeof rawMime === 'string' && /^[a-z0-9.+-]+\/[a-z0-9.+-]+$/i.test(rawMime.trim())) {
    return rawMime.trim().toLowerCase();
  }
  return artifactMimeType(filename);
}

interface ResolvedEvalFileSpec {
  key: string;
  filename: string;
  mimeType: string;
  b64: string;
}

/**
 * Resolves controlled `browser_evaluate.files` descriptors into an in-memory File injection wrapper.
 * Local `file` paths reuse the same TOCTOU-safe staging, SHA-256 hashing, and critical confirmation as `browser_file_upload`.
 */
async function resolveAndWrapEvaluateFiles(
  ctx: BrowserHostContext,
  active: any,
  runId: string,
  liveUrl: string,
  callArgs: Record<string, unknown>,
  runOutputDir: string | undefined,
  authorizeForTool: (scope: string, detail: string, options?: { critical?: boolean }) => Promise<void>,
): Promise<void> {
  const rawFiles = callArgs.files;
  delete callArgs.files;
  if (rawFiles === undefined || rawFiles === null) return;
  if (!Array.isArray(rawFiles) || rawFiles.length === 0) {
    return;
  }
  if (rawFiles.length > MAX_EVAL_FILES) {
    throw browserExecutionError('INVALID_ARGUMENT', `browser_evaluate 单次最多注入 ${MAX_EVAL_FILES} 个文件`, 'not_started');
  }
  const rawFn = typeof callArgs.function === 'string' ? callArgs.function.trim() : '';
  if (!rawFn) {
    throw browserExecutionError('INVALID_ARGUMENT', 'browser_evaluate 注入 files 时必须提供 function 脚本', 'not_started');
  }

  const seenKeys = new Set<string>();
  const localIndices: number[] = [];
  const localPaths: string[] = [];
  const entries: Array<{
    key: string;
    filenameOverride?: string;
    preResolved?: { b64: string; mimeType?: string; filename?: string };
    source?: Record<string, unknown>;
  }> = [];

  for (let i = 0; i < rawFiles.length; i++) {
    const item = rawFiles[i];
    if (!item || typeof item !== 'object' || Array.isArray(item)) {
      throw browserExecutionError('INVALID_ARGUMENT', 'files 每项必须为对象', 'not_started');
    }
    const obj = item as Record<string, unknown>;
    const key = typeof obj.key === 'string' ? obj.key.trim() : '';
    if (!EVAL_FILE_KEY_RE.test(key)) {
      throw browserExecutionError('INVALID_ARGUMENT', `无效的文件键名: ${key || '(空)'}`, 'not_started');
    }
    if (seenKeys.has(key)) {
      throw browserExecutionError('INVALID_ARGUMENT', `重复的文件键名: ${key}`, 'not_started');
    }
    seenKeys.add(key);
    const filenameOverride = typeof obj.filename === 'string' && obj.filename.trim() ? path.basename(obj.filename.trim()) : undefined;
    if (typeof obj.dataBase64 === 'string' && obj.dataBase64.length > 0) {
      entries.push({
        key,
        filenameOverride,
        preResolved: {
          b64: obj.dataBase64,
          mimeType: typeof obj.mimeType === 'string' ? obj.mimeType : undefined,
          filename: typeof obj.filename === 'string' ? obj.filename : undefined,
        },
      });
      continue;
    }
    const src = obj.source;
    if (!src || typeof src !== 'object' || Array.isArray(src)) {
      throw browserExecutionError('INVALID_ARGUMENT', `files[${key}] 缺少有效 source`, 'not_started');
    }
    const srcObj = src as Record<string, unknown>;
    const srcType = String(srcObj.type || '');
    if (srcType === 'file') {
      const filePath = typeof srcObj.path === 'string' ? srcObj.path.trim() : '';
      if (!filePath || !path.isAbsolute(filePath)) {
        throw browserExecutionError('INVALID_UPLOAD_PATH', `files[${key}] 的本地路径必须为绝对路径`, 'not_started');
      }
      localIndices.push(i);
      localPaths.push(filePath);
    } else if (srcType !== 'imageRef' && srcType !== 'artifact') {
      throw browserExecutionError('INVALID_ARGUMENT', `files[${key}].source.type 仅支持 imageRef / file / artifact`, 'not_started');
    }
    entries.push({ key, filenameOverride, source: srcObj });
  }

  let stagedBatch: StagedUploadBatch | undefined;
  const specs: ResolvedEvalFileSpec[] = [];
  let totalBytes = 0;

  try {
    if (localPaths.length > 0) {
      stagedBatch = await authorizeAndStageUploadPaths(localPaths, liveUrl, runOutputDir, authorizeForTool);
      await stagedBatch.verifyIntegrity();
    }
    const stagedMap = new Map<number, string>();
    for (let idx = 0; idx < localIndices.length; idx++) {
      stagedMap.set(localIndices[idx], stagedBatch!.paths[idx]);
    }

    for (let i = 0; i < entries.length; i++) {
      const entry = entries[i];
      let b64 = '';
      let filename = entry.filenameOverride || `${entry.key}.bin`;
      let mimeType = '';

      if (entry.preResolved) {
        b64 = entry.preResolved.b64;
        filename = entry.filenameOverride || (entry.preResolved.filename ? path.basename(entry.preResolved.filename) : `${entry.key}.png`);
        mimeType = guessEvalMimeType(filename, entry.preResolved.mimeType);
      } else if (entry.source?.type === 'file') {
        const stagedPath = stagedMap.get(i)!;
        const buf = await readFile(stagedPath);
        b64 = buf.toString('base64');
        filename = entry.filenameOverride || path.basename(stagedPath);
        mimeType = guessEvalMimeType(filename);
      } else if (entry.source?.type === 'imageRef') {
        const imgId = typeof entry.source.id === 'string' ? entry.source.id.trim() : '';
        if (!imgId || !ctx.images) {
          throw browserExecutionError('IMAGE_REF_NOT_FOUND', `未找到可注入的图片引用: ${imgId || '(空)'}`, 'not_started');
        }
        const resolved = await ctx.images.image(active.chatId, imgId);
        const imgPart = Array.isArray(resolved?.content)
          ? resolved.content.find((p: any) => p && p.type === 'image' && typeof p.data === 'string' && p.data)
          : null;
        if (!imgPart) {
          throw browserExecutionError('IMAGE_REF_NOT_FOUND', `图片引用 ${imgId} 缺少有效图像数据`, 'not_started');
        }
        b64 = imgPart.data;
        filename = entry.filenameOverride || path.basename(String(resolved?.meta?.name || `${imgId}.png`));
        mimeType = guessEvalMimeType(filename, imgPart.mimeType || resolved?.meta?.mimeType);
      } else if (entry.source?.type === 'artifact') {
        const artName = typeof entry.source.name === 'string' ? entry.source.name.trim() : '';
        if (!artName || !ctx.artifacts) {
          throw browserExecutionError('FILE_NOT_FOUND', `无法读取工作区产物: ${artName || '(空)'}`, 'not_started');
        }
        const artPath = await ctx.artifacts.resolveAnalysisInput(active.chatId, artName, runId);
        const buf = await readFile(artPath);
        b64 = buf.toString('base64');
        filename = entry.filenameOverride || path.basename(artName);
        mimeType = guessEvalMimeType(filename);
      }

      const estimatedBytes = Math.floor((b64.length * 3) / 4);
      if (estimatedBytes <= 0) {
        throw browserExecutionError('INVALID_ARGUMENT', `files[${entry.key}] 文件内容为空`, 'not_started');
      }
      if (estimatedBytes > MAX_EVAL_SINGLE_FILE_BYTES) {
        throw browserExecutionError('INVALID_ARGUMENT', `files[${entry.key}] 超过单文件 20 MiB 上限`, 'not_started');
      }
      totalBytes += estimatedBytes;
      if (totalBytes > MAX_EVAL_TOTAL_FILE_BYTES) {
        throw browserExecutionError('INVALID_ARGUMENT', 'browser_evaluate 注入文件总大小超过 32 MiB 上限', 'not_started');
      }
      specs.push({ key: entry.key, filename, mimeType, b64 });
    }
  } finally {
    if (stagedBatch) {
      await stagedBatch.cleanup();
    }
  }

  const hasElementTarget = typeof callArgs.ref === 'string' && callArgs.ref.trim().length > 0;
  const serializedSpecs = JSON.stringify(specs);
  callArgs.function = hasElementTarget
    ? `async (__dvEl) => {
  const __dvSpecs = ${serializedSpecs};
  const __dvFiles = Object.create(null);
  for (const __item of __dvSpecs) {
    const __bin = atob(__item.b64);
    const __bytes = new Uint8Array(__bin.length);
    for (let __i = 0; __i < __bin.length; __i++) __bytes[__i] = __bin.charCodeAt(__i);
    __dvFiles[__item.key] = new File([__bytes], __item.filename, { type: __item.mimeType });
  }
  const __dvUserFn = (${rawFn});
  if (typeof __dvUserFn !== 'function') throw new TypeError('browser_evaluate function 必须为函数');
  return await __dvUserFn(__dvEl, __dvFiles);
}`
    : `async () => {
  const __dvSpecs = ${serializedSpecs};
  const __dvFiles = Object.create(null);
  for (const __item of __dvSpecs) {
    const __bin = atob(__item.b64);
    const __bytes = new Uint8Array(__bin.length);
    for (let __i = 0; __i < __bin.length; __i++) __bytes[__i] = __bin.charCodeAt(__i);
    __dvFiles[__item.key] = new File([__bytes], __item.filename, { type: __item.mimeType });
  }
  const __dvUserFn = (${rawFn});
  if (typeof __dvUserFn !== 'function') throw new TypeError('browser_evaluate function 必须为函数');
  return await __dvUserFn(__dvFiles);
}`;
}

function sanitizeOfficialToolArgs(name: string, rawArgs: Record<string, unknown>): Record<string, unknown> {
  const callArgs: Record<string, unknown> = { ...rawArgs };
  delete callArgs.tabId;
  if (name === 'browser_navigate') {
    callArgs.url = validateNavigateUrl(callArgs.url);
  }
  if (typeof callArgs.filename === 'string' && callArgs.filename.trim()) {
    callArgs.filename = validateSafeOutputFilename(callArgs.filename);
  }
  return callArgs;
}

interface StagedUploadBatch {
  paths: string[];
  verifyIntegrity: () => Promise<void>;
  cleanup: () => Promise<void>;
}

async function hashFileSha256(filePath: string): Promise<{ sha256: string; bytes: number }> {
  const data = await readFile(filePath);
  return {
    sha256: createHash('sha256').update(data).digest('hex'),
    bytes: data.byteLength,
  };
}

/**
 * TOCTOU-safe local file upload authorization:
 * 1. Resolves realpath and stages immutable copies into the isolated run output dir FIRST.
 * 2. Computes SHA-256 and byte size of each staged copy and displays them in the critical confirmation prompt.
 * 3. Cleans up immediately if authorization is denied/aborted, and re-verifies hashes before MCP dispatch.
 */
async function authorizeAndStageUploadPaths(
  paths: unknown,
  liveUrl: string,
  runOutputDir: string | undefined,
  authorize: (scope: string, detail: string, options?: { critical?: boolean }) => Promise<void>,
): Promise<StagedUploadBatch> {
  if (!Array.isArray(paths) || paths.length === 0) {
    return { paths: [], verifyIntegrity: async () => {}, cleanup: async () => {} };
  }
  const resolved: string[] = [];
  for (const raw of paths) {
    if (typeof raw !== 'string' || !raw.trim() || raw.includes('\0') || !path.isAbsolute(raw)) {
      throw browserExecutionError('INVALID_UPLOAD_PATH', '上传文件路径必须为有效的本地绝对路径', 'not_started');
    }
    try {
      resolved.push(await realpath(raw));
    } catch {
      throw browserExecutionError('UPLOAD_FILE_NOT_FOUND', `上传文件不存在或不可访问: ${path.basename(raw)}`, 'not_started');
    }
  }

  let uploadBatchDir: string | undefined;
  const stagedEntries: Array<{ src: string; staged: string; sha256: string; bytes: number }> = [];
  const cleanup = async () => {
    if (uploadBatchDir) {
      await rm(uploadBatchDir, { recursive: true, force: true }).catch(() => {});
    }
  };

  try {
    if (runOutputDir) {
      uploadBatchDir = path.join(runOutputDir, 'uploads', randomUUID().slice(0, 8));
      await mkdir(uploadBatchDir, { recursive: true });
    }
    const usedNames = new Set<string>();
    for (let i = 0; i < resolved.length; i++) {
      const src = resolved[i];
      let targetPath = src;
      if (uploadBatchDir) {
        let base = path.basename(src);
        if (usedNames.has(base)) {
          base = `${i}_${base}`;
        }
        usedNames.add(base);
        targetPath = path.join(uploadBatchDir, base);
        await copyFile(src, targetPath);
      }
      const { sha256, bytes } = await hashFileSha256(targetPath);
      stagedEntries.push({ src, staged: targetPath, sha256, bytes });
    }

    const targetOrigin = /^https?:/.test(liveUrl) ? new URL(liveUrl).origin : liveUrl || 'current-page';
    const summary = stagedEntries.map((e) => `${path.basename(e.src)} (${e.bytes}B, sha256:${e.sha256.slice(0, 12)})`).join(', ');
    await authorize(
      `file-upload:${targetOrigin}:${stagedEntries.map((e) => e.sha256).join('|')}`,
      `向页面 (${targetOrigin}) 上传本地文件：${summary}\n${stagedEntries.map((e) => e.src).join('\n')}`,
      { critical: true },
    );

    const verifyIntegrity = async () => {
      for (const entry of stagedEntries) {
        const current = await hashFileSha256(entry.staged);
        if (current.sha256 !== entry.sha256) {
          throw browserExecutionError('UPLOAD_FILE_MODIFIED', `暂存上传文件校验不一致，已中止上传: ${path.basename(entry.src)}`, 'not_started');
        }
      }
    };

    return {
      paths: stagedEntries.map((e) => e.staged),
      verifyIntegrity,
      cleanup,
    };
  } catch (error) {
    await cleanup();
    throw error;
  }
}

function getAuthorizedSessionTabs(ctx: BrowserHostContext, active: any): Array<{
  index: number;
  tabId: string;
  url: string;
  title: string;
  role: 'agent' | 'initial' | 'shared_readonly';
  active: boolean;
}> {
  ctx.pruneSharedGrants(active);
  const items = Array.isArray(ctx.tabs.items) ? ctx.tabs.items : [];
  const allowed: Array<{
    index: number;
    tabId: string;
    url: string;
    title: string;
    role: 'agent' | 'initial' | 'shared_readonly';
    active: boolean;
  }> = [];
  for (const tab of items) {
    if (!tab) continue;
    const isOwned = tab.id === active.initialTabId || active.agentTabs.has(tab.id);
    if (tab.hidden && !isOwned) continue;
    if (!ctx.isTabAllowed(active, tab.id)) continue;
    const role: 'agent' | 'initial' | 'shared_readonly' = active.agentTabs.has(tab.id)
      ? 'agent'
      : tab.id === active.initialTabId
        ? 'initial'
        : 'shared_readonly';
    allowed.push({
      index: allowed.length,
      tabId: tab.id,
      url: tab.view?.webContents?.getURL?.() || tab.url || '',
      title: tab.title || tab.view?.webContents?.getTitle?.() || '',
      role,
      active: tab.id === active.target.tabId,
    });
  }
  return allowed;
}

async function handleAuthorizedBrowserTabs(
  ctx: BrowserHostContext,
  active: any,
  runId: string,
  tabArgs: Record<string, unknown>,
  workContext?: BrowserRunContext,
): Promise<Record<string, unknown>> {
  if ('isolatedContext' in tabArgs && tabArgs.isolatedContext !== undefined && tabArgs.isolatedContext !== '' && tabArgs.isolatedContext !== 'default') {
    throw browserExecutionError('FORBIDDEN_ISOLATED_CONTEXT', '禁止创建宿主未登记的 isolatedContext 标签页', 'not_started');
  }
  const action = String(tabArgs.action || 'list');
  const sessionTabs = getAuthorizedSessionTabs(ctx, active);

  const resolveTargetTab = (requireExplicit: boolean) => {
    if (typeof tabArgs.tabId === 'string' && tabArgs.tabId.trim()) {
      const found = sessionTabs.find((t) => t.tabId === tabArgs.tabId);
      if (!found) throw browserExecutionError('TAB_ACCESS_DENIED', '目标标签页未授权或不存在', 'not_started');
      return found;
    }
    if (tabArgs.index !== undefined) {
      if (typeof tabArgs.index !== 'number' || !Number.isInteger(tabArgs.index) || tabArgs.index < 0) {
        throw browserExecutionError('TAB_INDEX_OUT_OF_RANGE', `标签页索引无效: ${String(tabArgs.index)}`, 'not_started');
      }
      const found = sessionTabs[tabArgs.index];
      if (!found) throw browserExecutionError('TAB_INDEX_OUT_OF_RANGE', `标签页索引超出已授权范围: ${tabArgs.index}`, 'not_started');
      return found;
    }
    if (requireExplicit) {
      throw browserExecutionError('INVALID_ARGUMENT', '切换标签页需要提供有效的 index 或 tabId', 'not_started');
    }
    const current = sessionTabs.find((t) => t.active) ?? sessionTabs[0];
    if (!current) throw browserExecutionError('TAB_NOT_FOUND', '当前没有已授权的标签页', 'not_started');
    return current;
  };

  if (action === 'list') {
    const lines = sessionTabs.map(
      (t) => `- ${t.index}: ${t.active ? '(current) ' : ''}[${t.title || 'Untitled'}](${t.url || 'about:blank'}) [tabId=${t.tabId}, role=${t.role}]`,
    );
    const activeTab = sessionTabs.find((t) => t.active);
    return {
      source: 'official_playwright_mcp',
      tool: 'browser_tabs',
      action: 'list',
      activeTabId: activeTab ? activeTab.tabId : null,
      hasActiveTab: Boolean(activeTab),
      tabs: sessionTabs,
      content: [{ type: 'text', text: lines.length ? `### Open tabs\n${lines.join('\n')}` : '### Open tabs\n(none)' }],
    };
  }

  if (action === 'new') {
    let validatedUrl: string | undefined;
    if (typeof tabArgs.url === 'string' && tabArgs.url.trim()) {
      validatedUrl = validateNavigateUrl(tabArgs.url);
      ctx.webPolicy(active).assertWebTarget?.(validatedUrl);
    }
    await ctx.authorizeBrowserOperation(
      runId,
      'tabs',
      validatedUrl ? `browser_tabs(new) · ${validatedUrl}` : 'browser_tabs(new) · 创建新标签页',
      active.target.tabId,
    );
    if (validatedUrl) {
      const origin = new URL(validatedUrl).origin;
      await ctx.authorize(runId, 'web:' + origin, `browser_tabs(new) · ${validatedUrl}`);
      active.controller.signal.throwIfAborted();
    }
    const newTabId = workContext ? ctx.tools.ensureWorkTab(workContext) : ctx.tabs.create('', { activate: false, agentWork: true });
    ctx.claimTab(active.runId, newTabId);
    active.agentTabs.add(newTabId);
    active.target.tabId = newTabId;
    if (validatedUrl) {
      const origin = new URL(validatedUrl).origin;
      await ctx.tools.navigateWithMetadata(
        newTabId,
        validatedUrl,
        active.controller.signal,
        origin,
        ctx.webPolicy(active).assertWebTarget,
      );
      getPlaywrightProvider(ctx)?.invalidateTab?.(newTabId);
    }
    ctx.changed();
    const updated = getAuthorizedSessionTabs(ctx, active);
    const lines = updated.map(
      (t) => `- ${t.index}: ${t.active ? '(current) ' : ''}[${t.title || 'Untitled'}](${t.url || 'about:blank'}) [tabId=${t.tabId}, role=${t.role}]`,
    );
    return {
      source: 'official_playwright_mcp',
      tool: 'browser_tabs',
      action: 'new',
      tabId: newTabId,
      activeTabId: newTabId,
      hasActiveTab: true,
      ...(validatedUrl ? { url: validatedUrl } : {}),
      tabs: updated,
      content: [{ type: 'text', text: `### Open tabs\n${lines.join('\n')}` }],
    };
  }

  if (action === 'select') {
    if (sessionTabs.length === 0) {
      throw browserExecutionError('NO_ACTIVE_TAB', '当前任务没有可操作的已授权标签页，请先使用 browser_tabs(action="new") 创建标签页', 'not_started');
    }
    const target = resolveTargetTab(true);
    ctx.assertSharedTabAccess(active, target.tabId);
    await ctx.authorizeBrowserOperation(runId, 'tabs', `browser_tabs(select) · ${target.url || target.tabId}`, target.tabId);
    ctx.claimTab(active.runId, target.tabId);
    active.target.tabId = target.tabId;
    ctx.changed();
    const updated = getAuthorizedSessionTabs(ctx, active);
    const lines = updated.map(
      (t) => `- ${t.index}: ${t.active ? '(current) ' : ''}[${t.title || 'Untitled'}](${t.url || 'about:blank'}) [tabId=${t.tabId}, role=${t.role}]`,
    );
    return {
      source: 'official_playwright_mcp',
      tool: 'browser_tabs',
      action: 'select',
      tabId: target.tabId,
      activeTabId: target.tabId,
      hasActiveTab: true,
      tabs: updated,
      content: [{ type: 'text', text: `### Open tabs\n${lines.join('\n')}` }],
    };
  }

  if (action === 'close') {
    if (sessionTabs.length === 0) {
      throw browserExecutionError('NO_ACTIVE_TAB', '当前任务没有可关闭的已授权标签页', 'not_started');
    }
    const target = resolveTargetTab(false);
    if (target.role === 'shared_readonly') {
      throw browserExecutionError('TAB_CLOSE_FORBIDDEN', '共享只读标签页禁止关闭', 'not_started');
    }
    if (target.role === 'initial') {
      await ctx.authorize(
        runId,
        `close-user-tab:${target.tabId}`,
        `关闭用户标签页：${target.title || target.url || target.tabId}`,
        { critical: true },
      );
    } else {
      await ctx.authorizeBrowserOperation(runId, 'tabs', `browser_tabs(close) · ${target.url || target.tabId}`, target.tabId);
    }
    active.agentTabs.delete(target.tabId);
    ctx.releaseOwnerIfMatch(target.tabId, active.runId);
    getPlaywrightProvider(ctx)?.invalidateTab?.(target.tabId, { clearQuarantine: true });
    if (ctx.tabs.items.some((t) => t.id === target.tabId)) {
      ctx.tabs.close(target.tabId);
    }
    const remaining = getAuthorizedSessionTabs(ctx, active);
    if (active.target.tabId === target.tabId || !remaining.some((t) => t.tabId === active.target.tabId)) {
      const next =
        remaining.find((t) => t.role === 'initial') ??
        remaining.find((t) => t.role === 'agent') ??
        remaining[0];
      active.target.tabId = next ? next.tabId : '';
    }
    ctx.changed();
    const updated = getAuthorizedSessionTabs(ctx, active);
    const hasActiveTab = Boolean(active.target.tabId);
    const summaryText = hasActiveTab
      ? `Closed tab ${target.tabId}. Active tab is now ${active.target.tabId}.`
      : `Closed tab ${target.tabId}. No authorized tabs remain; use browser_tabs(action="new") to open a tab.`;
    return {
      source: 'official_playwright_mcp',
      tool: 'browser_tabs',
      action: 'close',
      closedTabId: target.tabId,
      activeTabId: active.target.tabId || null,
      hasActiveTab,
      tabs: updated,
      content: [{ type: 'text', text: summaryText }],
    };
  }

  throw browserExecutionError('INVALID_TAB_ACTION', `不支持的标签页操作: ${action}`, 'not_started');
}

function inferImageMimeType(typeHint?: unknown, filename?: string): string {
  const t = typeof typeHint === 'string' ? typeHint.toLowerCase() : '';
  if (t === 'jpeg' || t === 'jpg') return 'image/jpeg';
  if (t === 'webp') return 'image/webp';
  if (t === 'png') return 'image/png';
  const guessed = filename ? artifactMimeType(filename) : '';
  return guessed.startsWith('image/') ? guessed : 'image/png';
}

function extractOutputFileHint(result: any, runOutputDir: string): string | undefined {
  if (typeof result?.path === 'string' && result.path.trim()) return result.path.trim();
  const text = extractMcpText(result);
  if (!text) return undefined;
  // Match markdown link targets or inline paths pointing inside runOutputDir or a simple image filename
  const mdLinkMatch = text.match(/\]\(([^)\r\n]+?\.(?:png|jpe?g|webp))\)/i);
  if (mdLinkMatch?.[1]) return mdLinkMatch[1].trim();
  const normalizedRoot = runOutputDir.replace(/\\/g, '/').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const absRe = new RegExp(`(${normalizedRoot}[^\\s"')\\]]+\\.(?:png|jpe?g|webp))`, 'i');
  const absMatch = text.replace(/\\/g, '/').match(absRe);
  if (absMatch?.[1]) return absMatch[1];
  const relMatch = text.match(/\b([a-zA-Z0-9._-]+\.(?:png|jpe?g|webp))\b/i);
  if (relMatch?.[1]) return relMatch[1];
  return undefined;
}

async function stageMcpScreenshot(
  result: any,
  chatId: string,
  images: ChatImages | undefined,
  signal: AbortSignal,
  fallbackFilename?: string,
  runOutputDir?: string,
  typeHint?: unknown,
): Promise<void> {
  if (!images || !result || typeof result !== 'object') return;
  if (Array.isArray(result.content)) {
    const imgPart = result.content.find(
      (item: any) => item && typeof item === 'object' && item.type === 'image' && typeof item.data === 'string' && item.data.length > 0,
    );
    if (imgPart) {
      const bytes = Buffer.from(imgPart.data, 'base64');
      let meta;
      try {
        meta = await images.save(chatId, bytes, fallbackFilename || 'browser-screenshot.png');
      } catch (error) {
        throw browserExecutionError(
          'SCREENSHOT_REGISTRATION_FAILED',
          `截图资源登记失败: ${error instanceof Error ? error.message : String(error)}`,
          'failed',
        );
      }
      result.attachmentId = meta.id;
      result.width = meta.width;
      result.height = meta.height;
      result.modelWidth = meta.modelWidth;
      result.modelHeight = meta.modelHeight;
      result.imageMeta = meta;
      return;
    }
  }
  const fileCandidate = fallbackFilename || (runOutputDir ? extractOutputFileHint(result, runOutputDir) : undefined);
  if (fileCandidate && runOutputDir && !result.attachmentId) {
    const containedPath = await resolveContainedRunFile(runOutputDir, fileCandidate);
    const safeName = path.basename(containedPath);
    let bytes: Buffer;
    let meta;
    try {
      bytes = await readFile(containedPath);
      meta = await images.save(chatId, bytes, safeName);
    } catch (error) {
      throw browserExecutionError(
        'SCREENSHOT_REGISTRATION_FAILED',
        `受控目录截图文件登记失败: ${error instanceof Error ? error.message : String(error)}`,
        'failed',
      );
    }
    result.attachmentId = meta.id;
    result.width = meta.width;
    result.height = meta.height;
    result.modelWidth = meta.modelWidth;
    result.modelHeight = meta.modelHeight;
    result.imageMeta = meta;
    if (!Array.isArray(result.content)) result.content = [];
    result.content.push({ type: 'image', mimeType: inferImageMimeType(typeHint, safeName), data: bytes.toString('base64') });
    return;
  }
  if (typeof result.path === 'string' && !result.attachmentId) {
    const staged = await images.local(chatId, result.path, async () => {}, signal);
    if (staged?.meta?.id) {
      result.attachmentId = staged.meta.id;
      result.width = staged.meta.width;
      result.height = staged.meta.height;
      result.modelWidth = staged.meta.modelWidth;
      result.modelHeight = staged.meta.modelHeight;
      result.imageMeta = staged.meta;
      return;
    }
  }
  if (!result.attachmentId) {
    throw browserExecutionError(
      'SCREENSHOT_REGISTRATION_FAILED',
      '截图已返回但未能登记为受控图片资源',
      'failed',
    );
  }
}

function getPlaywrightProvider(ctx: BrowserHostContext): BrowserExecutionProvider | undefined {
  return ctx.builtinMcp?.get('playwright') as BrowserExecutionProvider | undefined;
}

async function callBuiltinPlaywright(
  ctx: BrowserHostContext,
  target: BrowserTarget,
  name: string,
  callArgs: Record<string, unknown>,
  signal: AbortSignal,
  callContext?: BrowserCallContext,
): Promise<any> {
  if (!ctx.builtinMcp?.get('playwright')) {
    throw browserExecutionError('PLAYWRIGHT_UNAVAILABLE', '官方 Playwright MCP 后端未配置', 'not_started');
  }
  return ctx.builtinMcp.callTool('playwright', target, name, callArgs, signal, callContext);
}

/**
 * Shared post-processing for official MCP tool results across BOTH main runs and worker subagents:
 * - Redacts saved snapshot files strictly inside the controlled run output directory
 * - Registers screenshot resources (inline or file-backed) before reporting completion
 * - Binds authoritative tabId / pageRevision metadata and redacts all sensitive output fields
 */
async function finalizeOfficialToolResult(
  ctx: BrowserHostContext,
  active: any,
  runId: string,
  tabId: string,
  toolName: string,
  callArgs: Record<string, unknown>,
  result: any,
  signal: AbortSignal,
): Promise<void> {
  const runOutputDir = getPlaywrightProvider(ctx)?.getRunOutputDir?.(runId);
  if (toolName === 'browser_snapshot' && typeof callArgs.filename === 'string') {
    await redactSavedSnapshotFile(callArgs.filename, runOutputDir);
  }
  if (toolName === 'browser_take_screenshot') {
    const fname = typeof callArgs.filename === 'string' ? callArgs.filename : undefined;
    await stageMcpScreenshot(result, active.chatId, ctx.images, signal, fname, runOutputDir, callArgs.type);
    if (result && typeof result === 'object') {
      result.tabId = tabId;
      const postTab = (ctx.tabs.items as any[])?.find?.((t) => t.id === tabId);
      if (postTab) result.pageRevision = postTab.revision;
    }
  }
  redactSensitiveBrowserOutput(toolName, result);
}

export async function handleBrowserHostMethod(
  ctx: BrowserHostContext,
  active: any,
  method: string,
  args: any,
): Promise<any> {
  if (method === 'research.preference') {
    const target = ctx.get(args.runId);
    if (
      target.runId !== args.runId ||
      !['prefer', 'only'].includes(args.mode) ||
      !Array.isArray(args.sources) ||
      !args.sources.length ||
      args.sources.length > 12
    ) {
      throw new Error('无效的调研来源偏好');
    }
    target.sourcePreference = { mode: args.mode, sources: args.sources.map(researchUrl) };
    return true;
  }
  if (method === 'research.lock') {
    if (typeof args.runId !== 'string' || args.runId !== active.runId) throw new Error('只能锁定父任务的调研范围');
    ctx.setResearchLock(active.runId, Boolean(args.locked));
    return true;
  }
  if (method === 'tab.createIsolated') {
    if (
      active.researchLocked ||
      typeof args.runId !== 'string' ||
      !args.runId.startsWith(active.runId + ':worker:') ||
      !active.researchOrigins?.size
    ) {
      throw new Error('创建调研标签页需要用户先确认来源范围');
    }
    const existingTabId = active.workerTabs?.get(args.runId);
    if (existingTabId && ctx.tabs.items.some((t) => t.id === existingTabId)) return { tabId: existingTabId };
    if (existingTabId) throw new Error('子任务的调研标签页已关闭');
    const tabId = ctx.tabs.create('', {
      hidden: true,
      activate: false,
      researchOrigins: active.researchOrigins,
      researchUrls: active.researchUrls,
      agentWork: true,
    });
    ctx.claimTab(active.runId, tabId);
    active.agentTabs.add(tabId);
    (active.workerTabs ??= new Map()).set(args.runId, tabId);
    ctx.changed();
    return { tabId };
  }
  if (method === 'tab.closeIsolated') {
    ctx.closeResearchTab(active, args.runId);
    return true;
  }
  if (method === 'tab.state') {
    ctx.pruneSharedGrants(active);
    const reqTabId = typeof args?.tabId === 'string' && args.tabId.trim() ? args.tabId.trim() : active.target.tabId;
    const profileId =
      typeof active?.profileId === 'string' ? active.profileId : typeof args?.profileId === 'string' ? args.profileId : '';
    const tab = (ctx.tabs.items as any[])?.find?.((t) => t.id === reqTabId);
    if (!tab) {
      return { tabId: reqTabId, profileId, exists: false, closed: true, accessible: false, url: '', pageKey: '', pageRevision: 0, revision: 0 };
    }
    const accessible = ctx.isTabAllowed(active, reqTabId) && !active.revokedSharedTabs.has(reqTabId);
    const url = tab.view?.webContents?.getURL?.() || tab.url || '';
    const pageKey = createPageKey(url);
    const pageRevision = typeof tab.revision === 'number' ? tab.revision : 0;
    return {
      tabId: reqTabId,
      profileId,
      exists: true,
      closed: false,
      accessible,
      url,
      pageKey,
      pageRevision,
      revision: pageRevision,
    };
  }
  if (method !== 'browser.run') throw new Error('不支持的浏览器能力');

  if (args.name === 'browser_search') throw Object.assign(new Error('请使用 web_search 查找候选来源'), { code: 'TOOL_NOT_ALLOWED' });
  if (DEFAULT_BLOCKED_OFFICIAL_TOOLS.has(args.name)) {
    throw browserExecutionError('TOOL_BLOCKED_BY_POLICY', `安全策略已禁用工具: ${args.name}`, 'not_started');
  }
  ctx.assertBrowserAvailable(active);
  if (typeof args.name !== 'string' || !args.args || typeof args.args !== 'object' || Array.isArray(args.args)) {
    throw new Error('无效网页工具参数');
  }

  // ---- Isolated Research Worker Path ----
  const workerTabId = args.runId !== active.runId ? active.workerTabs?.get(args.runId) : undefined;
  if (workerTabId) {
    if (!RESEARCH_OFFICIAL_TOOLS.has(args.name) || ('tabId' in args.args && args.args.tabId !== workerTabId)) {
      throw new Error('调研子任务只能在自己的后台标签页使用只读网页工具');
    }
    const allowed = active.researchOrigins;
    const guarded = (url: unknown) => {
      if (!allowed?.has(researchOrigin(url)) || (active.researchUrls && !active.researchUrls.has(researchUrl(url)))) {
        throw new Error('网站超出已确认的调研来源范围');
      }
    };
    const workerSignal = ctx.signalFor ? ctx.signalFor(active, args.runId) : active.controller.signal;
    return ctx.withTabLock(workerTabId, async () => {
      workerSignal.throwIfAborted();
      ctx.assertBrowserAvailable(active);
      if (active.workerTabs?.get(args.runId) !== workerTabId) throw new Error('调研标签页已关闭');
      await ctx.tabs.get(workerTabId).researchReady;
      workerSignal.throwIfAborted();
      const tab = ctx.tabs.get(workerTabId);
      const expectedRevision = tab.revision;
      if (args.name === 'browser_navigate') {
        if (args.args.target === 'new' || args.args.activate === true || args.args.showInTabBar === true) {
          throw new Error('调研子任务只能在自己的后台标签页导航，不能新建或激活前台标签页');
        }
        guarded(args.args.url);
        tab.agentWork = true;
        tab.agentTargetGuard = guarded;
      }
      const liveUrl = tab.view?.webContents?.getURL?.() || tab.url || '';
      if (/^https?:/.test(liveUrl) && args.name !== 'browser_navigate') guarded(liveUrl);

      const verifyWorkerTarget = () => {
        workerSignal.throwIfAborted();
        ctx.assertBrowserAvailable(active);
        if (active.workerTabs?.get(args.runId) !== workerTabId) {
          throw browserExecutionError('TAB_CLOSED', '调研标签页已关闭', 'not_started');
        }
        const liveTab = ctx.tabs.get(workerTabId);
        if (liveTab.revision !== expectedRevision) {
          throw browserExecutionError('STALE_PAGE_REVISION', '调研页面已导航变化', 'not_started');
        }
        const currentUrl = liveTab.view?.webContents?.getURL?.() || liveTab.url || '';
        if (/^https?:/.test(currentUrl) && args.name !== 'browser_navigate') guarded(currentUrl);
      };
      verifyWorkerTarget();

      const callArgs = sanitizeOfficialToolArgs(args.name, args.args);
      const workerTarget: BrowserTarget = {
        runId: args.runId,
        profileId: active.profileId || '',
        tabId: workerTabId,
        pageRevision: expectedRevision,
      };
      const result: any = await callBuiltinPlaywright(ctx, workerTarget, args.name, callArgs, workerSignal, {
        verifyTarget: verifyWorkerTarget,
      });
      if (args.name === 'browser_navigate') {
        if (result && typeof result === 'object') {
          const postTab = (ctx.tabs.items as any[])?.find?.((t) => t.id === workerTabId);
          const postUrl = postTab?.view?.webContents?.getURL?.() || postTab?.url || (typeof callArgs.url === 'string' ? callArgs.url : '');
          if (postUrl) {
            result.url = postUrl;
            result.pageKey = createPageKey(postUrl);
          }
          if (postTab) {
            result.title = postTab.view?.webContents?.getTitle?.() || postTab.title || '';
            result.pageRevision = postTab.revision;
            result.revision = postTab.revision;
          }
        }
      }

      workerSignal.throwIfAborted();
      if (active.workerTabs?.get(args.runId) !== workerTabId) throw new Error('调研标签页已关闭');

      await finalizeOfficialToolResult(ctx, active, args.runId, workerTabId, args.name, callArgs, result, workerSignal);
      if (args.name === 'browser_snapshot' || args.name === 'browser_find') {
        const liveTab = ctx.tabs.get(workerTabId);
        const resp = liveTab.lastMainResponse;
        const pageUrl = liveTab.view?.webContents?.getURL?.() || liveTab.url || '';
        const text = extractMcpText(result);
        if (liveTab.revision !== expectedRevision) {
          result.evidenceError = '读取期间页面已导航变化，原页面证据已失效';
        } else if (liveTab.error) {
          result.evidenceError = `页面加载失败：${liveTab.error}`;
        } else if (/^https?:/.test(pageUrl)) {
          guarded(pageUrl);
          if (!resp || resp.revision !== liveTab.revision) {
            result.evidenceError = '未记录到当前页面的有效 HTTP 响应';
          } else if (resp.statusCode < 200 || resp.statusCode >= 300) {
            result.evidenceError = `页面返回 HTTP ${resp.statusCode}，非 2xx 有效正文响应`;
          } else if (!text.trim()) {
            result.evidenceError = '页面未读取到有效正文内容';
          } else {
            const url = new URL(pageUrl);
            url.username = '';
            url.password = '';
            url.hash = '';
            result.researchEvidence = {
              id: randomUUID(),
              accessedAt: Date.now(),
              url: url.href,
              origin: url.origin,
              statusCode: resp.statusCode,
              revision: liveTab.revision,
              title: String(liveTab.title || url.hostname).slice(0, 200),
              excerpt: redactSensitiveText(text.trim()).slice(0, 800),
            };
          }
        }
      }
      return { result, tabId: workerTabId, executionContext: { kind: 'worker', tabId: workerTabId } };
    });
  }

  if (active.researchLocked && args.name !== 'readImage') {
    throw new Error('调研计划等待用户确认，确认前已锁定网页访问');
  }
  if (active.researchOrigins || (args.runId !== active.runId && !['web_search', 'web_fetch', 'readImage'].includes(args.name))) {
    throw new Error('网页工具只能由已分配调研标签页的子任务使用');
  }

  const runTargetBase = active.target;
  const runSignal = ctx.signalFor?.(active, args.runId) ?? active.controller.signal;
  return ctx.withTabLock('run:' + args.runId, async () => {
    runSignal.throwIfAborted();
    ctx.assertBrowserAvailable(active);
    active.controller.signal.throwIfAborted();

    // ---- Product-independent image & web tools ----
    if (args.name === 'readImage') {
      if (!ctx.images) throw new Error('图片功能未配置');
      const source = args.args.source;
      if (Object.keys(args.args).some((key) => key !== 'source') || !source || typeof source !== 'object' || Array.isArray(source)) {
        throw new Error('无效图片来源');
      }
      let result;
      if ((source.type === 'attachment' || source.type === 'imageRef') && Object.keys(source).every((key) => key === 'type' || key === 'id')) {
        result = await ctx.images.image(active.chatId, source.id);
      } else if (source.type === 'file' && Object.keys(source).every((key) => key === 'type' || key === 'path')) {
        result = await ctx.images.local(
          active.chatId,
          source.path,
          (scope, detail) => ctx.authorize(args.runId, scope, detail).then(() => {}),
          active.controller.signal,
        );
      } else {
        throw new Error('图片来源必须是附件 ID、图片引用 ID 或本地绝对路径');
      }
      active.controller.signal.throwIfAborted();
      return { result, tabId: runTargetBase.tabId };
    }

    const isWorker = args.runId !== active.runId;
    let renderTabId: string | undefined;
    const workContext: BrowserRunContext = {
      workTabId: isWorker ? active.workerWorkTabs?.get(args.runId) : active.workTabId,
      setWorkTab(id) {
        workContext.workTabId = id;
        if (isWorker) (active.workerWorkTabs ??= new Map()).set(args.runId, id);
        else active.workTabId = id;
        active.agentTabs.add(id);
      },
      isAgentTab: id => active.agentTabs.has(id),
      protectedTabs: active.handedOffTabs,
      claimTab(id) { ctx.claimTab(active.runId, id); renderTabId = id; },
    };
    if (args.name === 'web_search' || args.name === 'web_fetch') {
      let authorization = Promise.resolve();
      const denied = new Map<string, Error>();
      const preference = active.sourcePreference;
      const input =
        args.name === 'web_search' && !args.args.domain && preference?.mode === 'only' && preference.sources.length === 1
          ? { ...args.args, domain: new URL(preference.sources[0]).hostname }
          : args.args;
      const signal = runSignal;
      const result = await ctx.tools.run(
        args.name,
        input,
        runTargetBase,
        (scope, detail) => {
          const decision = authorization.then(async () => {
            if (denied.has(scope)) throw denied.get(scope);
            try {
              await ctx.authorize(args.runId, scope, detail);
            } catch (error) {
              if ((error as { code?: string }).code === 'WEB_AUTH_DENIED') denied.set(scope, error as Error);
              throw error;
            }
          });
          authorization = decision.catch(() => {});
          return decision;
        },
        signal,
        {
          ...ctx.webPolicy(active),
          ...workContext,
          get workTabId() { return workContext.workTabId; },
          evaluateInTab:
            ctx.builtinMcp?.get('playwright')
              ? async (workTabId, fnScript, sig) => {
                  const tab = ctx.tabs.get(workTabId);
                  const evalRes = await callBuiltinPlaywright(
                    ctx,
                    { runId: args.runId, profileId: active.profileId || '', tabId: workTabId, pageRevision: tab.revision },
                    'browser_evaluate',
                    { function: fnScript },
                    sig,
                  );
                  if (evalRes?.isError) throw new Error('后台页面读取失败');
                  if (evalRes && typeof evalRes === 'object') {
                    if ('value' in evalRes) return evalRes.value;
                    const txt = extractMcpText(evalRes).trim();
                    if (txt) {
                      const fenceMatch = txt.match(/```json\s*([\s\S]*?)```/i);
                      const section = txt.match(/^### Result\s*\n([\s\S]*?)(?=\n### |$)/m);
                      const raw = fenceMatch ? fenceMatch[1].trim() : section ? section[1].trim() : txt;
                      try {
                        return JSON.parse(raw);
                      } catch {
                        return section || fenceMatch ? undefined : raw;
                      }
                    }
                  }
                  return evalRes;
                }
              : undefined,
        },
      );
      active.controller.signal.throwIfAborted();
      const tabContext = ctx.liveTabContext(runTargetBase.tabId, active);
      return { result, tabId: runTargetBase.tabId, executionContext: renderTabId ? { kind: isWorker ? 'worker' : 'work', tabId: renderTabId } : { kind: 'http' }, ...(tabContext ? { tabContext } : {}) };
    }

    // ---- Authorized Host-managed `browser_tabs` lifecycle ----
    if (args.name === 'browser_tabs') {
      const background = args.environment === 'work' && args.args.action === 'new';
      const tabRes = await handleAuthorizedBrowserTabs(ctx, active, args.runId, args.args, background ? workContext : undefined);
      if (args.environment === 'open' && args.args.action === 'new') ctx.tabs.select(active.target.tabId);
      const tabContext = active.target.tabId ? ctx.liveTabContext(active.target.tabId, active) : undefined;
      return { result: tabRes, tabId: active.target.tabId, ...(tabContext ? { tabContext } : {}) };
    }

    // ---- Authorized Host-managed `browser_close` routed through unified tab governance ----
    if (args.name === 'browser_close') {
      const closeArgs: Record<string, unknown> = { action: 'close' };
      if (typeof args.args.tabId === 'string' && args.args.tabId.trim()) {
        closeArgs.tabId = args.args.tabId.trim();
      }
      const tabRes = await handleAuthorizedBrowserTabs(ctx, active, args.runId, closeArgs);
      const tabContext = active.target.tabId ? ctx.liveTabContext(active.target.tabId, active) : undefined;
      return { result: { ...tabRes, tool: 'browser_close' }, tabId: active.target.tabId, ...(tabContext ? { tabContext } : {}) };
    }

    // ---- Target Tab Access & Policy Classification ----
    const isOfficialReadOnly = OFFICIAL_READONLY_TOOLS.has(args.name);
    const isOfficialEval = OFFICIAL_EVAL_TOOLS.has(args.name);
    const isOfficialWrite = OFFICIAL_WRITE_TOOLS.has(args.name) || isOfficialEval;
    const isOfficialNav = OFFICIAL_NAVIGATION_TOOLS.has(args.name);
    const isOfficialTool = OFFICIAL_PLAYWRIGHT_TOOLS.has(args.name);

    const explicitReadOnlyTab =
      isOfficialReadOnly && typeof args.args.tabId === 'string' && args.args.tabId.trim() ? args.args.tabId.trim() : undefined;
    const explicitEvalTab =
      isOfficialEval && typeof args.args.tabId === 'string' && args.args.tabId.trim() ? args.args.tabId.trim() : undefined;

    const canEvaluateTab = (id: string) => {
      ctx.pruneSharedGrants(active);
      return !active.revokedSharedTabs.has(id) && !active.handedOffTabs?.has(id) && (id === active.initialTabId || active.agentTabs.has(id));
    };

    if (args.environment === 'work' && args.name === 'browser_navigate' && active.target.tabId === active.initialTabId) {
      active.target.tabId = ctx.tools.ensureWorkTab(workContext);
    }
    if (args.environment === 'open' && args.name === 'browser_navigate' && active.target.tabId === active.initialTabId) {
      await handleAuthorizedBrowserTabs(ctx, active, args.runId, { action: 'new' });
      ctx.tabs.select(active.target.tabId);
    }
    const destination = explicitReadOnlyTab ?? explicitEvalTab ?? runTargetBase.tabId;
    const isInPlaceNav =
      args.name === 'browser_navigate' ||
      args.name === 'browser_navigate_back';

    const assertDestinationAccess = () => {
      if (!destination) {
        throw browserExecutionError(
          'NO_ACTIVE_TAB',
          '当前任务没有可操作的已授权标签页，请先使用 browser_tabs(action="new") 创建标签页',
          'not_started',
        );
      }
      if (
        !explicitReadOnlyTab &&
        !explicitEvalTab &&
        !active.revokedSharedTabs.has(destination) &&
        !active.sharedTabGrants.has(destination) &&
        Array.isArray(ctx.tabs.items) &&
        !ctx.tabs.items.some((t) => t.id === destination)
      ) {
        throw browserExecutionError(
          'NO_ACTIVE_TAB',
          '当前任务没有可操作的已授权标签页，请先使用 browser_tabs(action="new") 创建标签页',
          'not_started',
        );
      }
      if (isOfficialEval && !canEvaluateTab(destination)) {
        throw browserExecutionError(
          'EVAL_TAB_FORBIDDEN',
          '目标标签页没有脚本执行控制权；共享只读页不允许执行任意 JavaScript',
          'not_started',
        );
      }
      if (explicitReadOnlyTab) {
        ctx.assertSharedTabAccess(active, explicitReadOnlyTab);
      } else {
        ctx.assertSharedTabAccess(active, destination);
        if (
          (isOfficialWrite || isInPlaceNav) &&
          active.sharedTabGrants.has(destination) &&
          !active.agentTabs.has(destination) &&
          destination !== active.initialTabId
        ) {
          throw Object.assign(new Error('共享标签页只允许读取'), { code: 'BROWSER_TAB_PROTECTED', executionStarted: false, phase: 'not_started' });
        }
      }
    };

    assertDestinationAccess();
    if (!explicitReadOnlyTab) {
      ctx.claimTab(active.runId, destination);
    }

    const result = await ctx.withTabLock(destination, async () => {
      ctx.assertBrowserAvailable(active);
      active.controller.signal.throwIfAborted();
      assertDestinationAccess();
      const tab = ctx.tabs.get(destination);
      const liveUrl = tab.view?.webContents?.getURL?.() || tab.url || '';

      if (active.sourcePreference?.mode === 'only') {
        if (isOfficialWrite || isOfficialReadOnly) {
          if (/^https?:/.test(liveUrl)) ctx.webPolicy(active).assertWebTarget(liveUrl);
        }
        if (args.name === 'browser_navigate' && typeof args.args.url === 'string' && /^https?:/.test(args.args.url)) {
          ctx.webPolicy(active).assertWebTarget(args.args.url);
        }
      }

      const guard = isOfficialWrite && (!active.agentTabs.has(destination) || tab.agentWork === false);
      if (guard) tab.agentNavigationGuards = (tab.agentNavigationGuards ?? 0) + 1;

      try {
        let toolResult: any;
        // Official @playwright/mcp execution path (including any newly-published official tools)
        const pwProvider = getPlaywrightProvider(ctx);
        const isDiscoveredOfficial =
          !isOfficialTool &&
          !PRODUCT_INDEPENDENT_TOOLS.has(args.name) &&
          Boolean(await pwProvider?.hasTool?.(args.name).catch(() => false));
        const useOfficialMcp = isOfficialTool || isDiscoveredOfficial;

        if (useOfficialMcp) {
          if (!pwProvider) {
            throw browserExecutionError('PLAYWRIGHT_UNAVAILABLE', '官方 Playwright MCP 后端未配置', 'not_started');
          }
          const expectedRevision = tab.revision;
          const expectedOrigin = /^https?:/.test(liveUrl) ? new URL(liveUrl).origin : '';
          const expectedProfileId = active.profileId || '';
          const authorizeForTool = async (scope: string, detail: string, options?: { critical?: boolean }) => {
            await ctx.authorize(args.runId, scope, detail, options);
          };

          const callArgs = sanitizeOfficialToolArgs(args.name, args.args);
          assertNotSensitiveCredentialInput(args.name, callArgs);

          const toolCaps = getBrowserToolCapabilities(args.name);
          if (args.name === 'browser_navigate' && typeof callArgs.url === 'string') {
            ctx.webPolicy(active).assertWebTarget(callArgs.url);
          }
          const opScope = browserOperationScopeForTool(args.name, callArgs);
          if (opScope) {
            const opDetail =
              args.name === 'browser_navigate' && typeof callArgs.url === 'string'
                ? `browser_navigate · ${callArgs.url}`
                : `${args.name} · ${liveUrl || '当前页面'}`;
            await ctx.authorizeBrowserOperation(args.runId, opScope, opDetail, destination);
          }

          // Unknown official MCP tools fail closed with critical user confirmation
          const requiresCriticalConfirm = toolCaps.confirmation === 'critical' && toolCaps.fileAccess !== 'upload';

          // Authorize target origin before executing official MCP tool
          if (args.name === 'browser_navigate' && typeof callArgs.url === 'string') {
            const destOrigin = new URL(callArgs.url).origin;
            await authorizeForTool('web:' + destOrigin, `browser_navigate · ${callArgs.url}`);
          } else if (requiresCriticalConfirm) {
            await authorizeForTool(
              `unknown-browser-tool:${args.name}:${expectedOrigin || 'page'}`,
              `待验证浏览器工具 ${args.name} · ${liveUrl || '当前页面'}`,
              { critical: true },
            );
          } else if (/^https?:/.test(liveUrl)) {
            const origin = new URL(liveUrl).origin;
            const scopePrefix = isOfficialEval ? 'web-eval:' : 'web:';
            await authorizeForTool(scopePrefix + origin, `${args.name} · ${liveUrl}`);
          }

          // TOCTOU-safe pre-confirmation staging, SHA-256 verification, and post-call cleanup for uploads
          let uploadBatch: StagedUploadBatch | undefined;
          if (OFFICIAL_FILE_UPLOAD_TOOLS.has(args.name) && Array.isArray(callArgs.paths) && callArgs.paths.length > 0) {
            const runOutDir = pwProvider.getRunOutputDir?.(args.runId);
            uploadBatch = await authorizeAndStageUploadPaths(callArgs.paths, liveUrl, runOutDir, authorizeForTool);
            callArgs.paths = uploadBatch.paths;
          }
          if (args.name === 'browser_evaluate' && callArgs.files !== undefined) {
            const runOutDir = pwProvider.getRunOutputDir?.(args.runId);
            await resolveAndWrapEvaluateFiles(ctx, active, args.runId, liveUrl, callArgs, runOutDir, authorizeForTool);
          }

          try {
            // Re-verify target state, identity, origin & revision after authorization wait
            const verifyTarget = () => {
              active.controller.signal.throwIfAborted();
              ctx.assertBrowserAvailable(active);
              if ((active.profileId || '') !== expectedProfileId) {
                throw browserExecutionError('STALE_PROFILE_CONTEXT', '授权后身份上下文已变化，已取消执行', 'not_started');
              }
              assertDestinationAccess();
              const liveTab = ctx.tabs.get(destination);
              if (liveTab.revision !== expectedRevision) {
                throw browserExecutionError('STALE_PAGE_REVISION', '授权后目标页面已导航变化，已取消执行', 'not_started');
              }
              const currentUrl = liveTab.view?.webContents?.getURL?.() || liveTab.url || '';
              const currentOrigin = /^https?:/.test(currentUrl) ? new URL(currentUrl).origin : '';
              if (expectedOrigin && currentOrigin && currentOrigin !== expectedOrigin) {
                throw browserExecutionError('STALE_PAGE_ORIGIN', '授权后目标页面来源已变化，已取消执行', 'not_started');
              }
              if (active.sourcePreference?.mode === 'only') {
                if (/^https?:/.test(currentUrl)) ctx.webPolicy(active).assertWebTarget(currentUrl);
              }
            };
            verifyTarget();
            if (uploadBatch) {
              await uploadBatch.verifyIntegrity();
            }

            const browserTarget: BrowserTarget = {
              runId: args.runId,
              profileId: active.profileId || '',
              tabId: destination,
              pageRevision: expectedRevision,
            };

            toolResult = await callBuiltinPlaywright(ctx, browserTarget, args.name, callArgs, active.controller.signal, {
              authorize: authorizeForTool,
              verifyTarget,
            });

            if (isOfficialNav) {
              if (toolResult && typeof toolResult === 'object') {
                const postTab = (ctx.tabs.items as any[])?.find?.((t) => t.id === destination);
                const postUrl = postTab?.view?.webContents?.getURL?.() || postTab?.url || (typeof callArgs.url === 'string' ? callArgs.url : '');
                if (postUrl) {
                  toolResult.url = postUrl;
                  toolResult.pageKey = createPageKey(postUrl);
                }
                if (postTab) {
                  toolResult.title = postTab.view?.webContents?.getTitle?.() || postTab.title || '';
                  toolResult.pageRevision = postTab.revision;
                  toolResult.revision = postTab.revision;
                  const mainResp = postTab.lastMainResponse;
                  if (mainResp && mainResp.revision === postTab.revision && typeof mainResp.statusCode === 'number' && mainResp.statusCode > 0) {
                    const reqUrl = typeof callArgs.url === 'string' ? callArgs.url : postUrl;
                    ctx.webPolicy(active).recordWebResponse?.(reqUrl, postUrl || reqUrl, mainResp.statusCode);
                    const classified = classifyHttpResponse(mainResp.statusCode);
                    toolResult.status = mainResp.statusCode;
                    toolResult.requestStatus = classified.requestStatus;
                    toolResult.contentStatus = classified.contentStatus;
                    toolResult.retryable = classified.retryable;
                    toolResult.executed = classified.executed;
                    toolResult.recovery = classified.recovery;
                    if (classified.failureReason) toolResult.failureReason = classified.failureReason;
                  }
                }
              }
            }
            await finalizeOfficialToolResult(ctx, active, args.runId, destination, args.name, callArgs, toolResult, active.controller.signal);
            if (ctx.resources && toolResult && typeof toolResult === 'object' && Array.isArray(toolResult.playwrightOutputs) && typeof toolResult.outputDir === 'string') {
              const resCtx = { profileId: active.profileId || '', chatId: active.chatId, runId: args.runId };
              const imported: Array<Record<string, unknown>> = [];
              for (let idx = 0; idx < toolResult.playwrightOutputs.length; idx++) {
                const desc = await ctx.resources.importPlaywrightOutput(
                  resCtx,
                  toolResult.outputDir,
                  args.runId,
                  toolResult.playwrightOutputs[idx],
                  typeof args.callId === 'string' ? args.callId : undefined,
                  idx,
                );
                imported.push({
                  resourceId: desc.resourceId,
                  version: desc.version,
                  name: desc.name,
                  mimeType: desc.mimeType,
                  capabilities: desc.capabilities,
                  status: desc.status,
                  preview: desc.preview,
                });
              }
              if (imported.length) toolResult.resources = imported;
              delete toolResult.outputDir;
            }
            if (isOfficialReadOnly) {
              assertDestinationAccess();
            }
          } finally {
            if (uploadBatch) {
              await uploadBatch.cleanup();
            }
          }
        } else {
          throw browserExecutionError('UNKNOWN_BROWSER_TOOL', `未知浏览器工具: ${args.name}`, 'not_started');
        }
        return toolResult;
      } finally {
        if (guard) tab.agentNavigationGuards = Math.max(0, (tab.agentNavigationGuards ?? 1) - 1);
      }
    });

    if (args.name !== 'browser_tabs') {
      const curTab = (ctx.tabs.items as any[])?.find?.((t) => t.id === active.target.tabId);
      const curUrl = curTab?.view?.webContents?.getURL?.() || curTab?.url || '';
      if (curTab && !curTab.hidden && /^(?:https?|artifact):/.test(curUrl)) {
        active.browserVisibleActive = true;
      }
    }

    ctx.changed();
    const tabContext = ctx.liveTabContext(runTargetBase.tabId, active);
    return { result, tabId: runTargetBase.tabId, executionContext: { kind: destination === active.workTabId ? 'work' : 'user', tabId: destination }, ...(tabContext ? { tabContext } : {}) };
  });
}
