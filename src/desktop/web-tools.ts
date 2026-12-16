import { bounded } from './control.js';
import { currentSearchEngine, searchURL } from './search-url.js';

const USER_AGENT =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';
const DEFAULT_FETCH_TIMEOUT_MS = 15_000;
const MAX_FETCH_BYTES = 2 * 1024 * 1024;
const DEFAULT_MAX_CHARS = 16_000;
const MAX_SEARCH_RESULTS = 10;
const MAX_BATCH_ITEMS = 5;
const MAX_BATCH_CONCURRENCY = 3;

export interface WebSearchResultItem {
  title: string;
  url: string;
  snippet: string;
}

export interface WebSearchResponse {
  query: string;
  engine: string;
  searchUrl: string;
  results: WebSearchResultItem[];
  httpStatus?: number;
  note?: string;
}

export interface WebFetchResponse {
  url: string;
  status: number;
  contentType: string;
  title: string;
  text: string;
  truncated: boolean;
}

type AuthorizeFn = (scope: string, detail: string) => Promise<void>;

function batchFailure(error: unknown) {
  const message = error instanceof Error ? error.message : String(error);
  const code = (error as {code?: string} | null)?.code;
  if (code === 'WEB_AUTH_DENIED') return {code: 'permission_denied', message};
  if (code === 'WEB_UNSUPPORTED_CONTENT') return {code: 'unsupported_content', message};
  if (code === 'WEB_INVALID_URL') return {code: 'invalid_url', message};
  if (code === 'WEB_TIMEOUT' || /超时|timed out/i.test(message)) return {code: 'timeout', message};
  return {code: 'request_failed', message};
}

function httpFailure(status: number) {
  const code = status === 429 ? 'rate_limited' : status === 401 || status === 403 ? 'access_blocked' : 'http_error';
  return {code, message: `HTTP ${status}`};
}

async function runBatch<T>(
  values: unknown, signal: AbortSignal, execute: (input: string) => Promise<T>,
  classify: (value: T) => ReturnType<typeof batchFailure> | undefined,
) {
  if (!Array.isArray(values) || values.length < 1 || values.length > MAX_BATCH_ITEMS ||
      values.some(value => typeof value !== 'string' || !value.trim())) {
    throw new Error('批量请求需要 1–5 个非空字符串');
  }
  const items = values as string[];
  const results = new Array<{input: string; ok: boolean; result?: T; error?: ReturnType<typeof batchFailure>}>(items.length);
  let next = 0;
  await Promise.all(Array.from({length: Math.min(items.length, MAX_BATCH_CONCURRENCY)}, async () => {
    while (!signal.aborted && next < items.length) {
      const index = next++;
      const input = items[index];
      try {
        const result = await execute(input);
        const error = classify(result);
        results[index] = error ? {input, ok: false, result, error} : {input, ok: true, result};
      } catch (error) {
        results[index] = {input, ok: false, error: batchFailure(error)};
      }
    }
  }));
  signal.throwIfAborted();
  return {items: results};
}

export function searchWeb(args: {query?: unknown; queries?: unknown}, authorize: AuthorizeFn, signal: AbortSignal, fetchImpl: FetchImpl = fetch) {
  if (args.queries === undefined) return runWebSearch(args.query, authorize, signal, fetchImpl);
  if (args.query !== undefined) throw new Error('query 和 queries 只能指定一个');
  return runBatch(args.queries, signal, query => runWebSearch(query, authorize, signal, fetchImpl), result =>
    result.httpStatus ? httpFailure(result.httpStatus) : result.results.length ? undefined :
      {code: 'no_results', message: result.note ?? '没有搜索结果'});
}

export function fetchWeb(args: {url?: unknown; urls?: unknown; maxChars?: unknown}, authorize: AuthorizeFn, signal: AbortSignal, fetchImpl: FetchImpl = fetch) {
  if (args.urls === undefined) return runWebFetch(args, authorize, signal, fetchImpl);
  if (args.url !== undefined) throw new Error('url 和 urls 只能指定一个');
  // Keep the entire batch within the normal single-page response ceiling.
  const requested = typeof args.maxChars === 'number' && Number.isFinite(args.maxChars) ? args.maxChars : DEFAULT_MAX_CHARS;
  const maxChars = Math.min(requested, 10_000);
  return runBatch(args.urls, signal, url => runWebFetch({url, maxChars}, authorize, signal, fetchImpl), result =>
    result.status >= 400 ? httpFailure(result.status) : undefined);
}

const NAMED_ENTITIES: Record<string, string> = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
  nbsp: ' ',
  ndash: '–',
  mdash: '—',
  hellip: '…',
  copy: '©',
  reg: '®',
};

export function decodeHtmlEntities(input: string): string {
  return input.replace(/&(#x[0-9a-fA-F]+|#\d+|[a-zA-Z]+);/g, (full, entity: string) => {
    if (entity.startsWith('#x') || entity.startsWith('#X')) {
      const code = Number.parseInt(entity.slice(2), 16);
      return Number.isFinite(code) && code > 0 ? String.fromCodePoint(code) : full;
    }
    if (entity.startsWith('#')) {
      const code = Number.parseInt(entity.slice(1), 10);
      return Number.isFinite(code) && code > 0 ? String.fromCodePoint(code) : full;
    }
    return NAMED_ENTITIES[entity] ?? full;
  });
}

export function stripHtmlTags(html: string): string {
  return decodeHtmlEntities(html.replace(/<[^>]+>/g, ' '))
    .replace(/\s+/g, ' ')
    .trim();
}

export function htmlToReadableText(html: string): { title: string; text: string } {
  const titleMatch = html.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
  const title = titleMatch ? stripHtmlTags(titleMatch[1]) : '';

  const cleaned = html
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/<(script|style|noscript|svg|template|head)\b[^>]*>[\s\S]*?<\/\1>/gi, ' ')
    .replace(/<br\s*\/?>/gi, '\n')
    .replace(/<\/(p|div|section|article|main|aside|header|footer|li|tr|h[1-6]|blockquote|pre)>/gi, '\n')
    .replace(/<(li|tr|h[1-6]|p|div)\b[^>]*>/gi, '\n')
    .replace(/<[^>]+>/g, ' ');

  const decoded = decodeHtmlEntities(cleaned);
  const lines = decoded
    .split(/\r?\n/)
    .map((line) => line.replace(/[ \t\f\v]+/g, ' ').trim())
    .filter(Boolean);

  return { title, text: lines.join('\n') };
}

function unwrapBingRedirect(rawUrl: string): string {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.hostname.endsWith('bing.com') && parsed.pathname === '/ck/a') {
      const u = parsed.searchParams.get('u');
      if (u && u.startsWith('a1')) {
        const b64 = u.slice(2).replace(/-/g, '+').replace(/_/g, '/');
        const decoded = Buffer.from(b64, 'base64').toString('utf8');
        if (/^https?:\/\//i.test(decoded)) return decoded;
      }
    }
  } catch {
    // Keep original URL on parse failure
  }
  return rawUrl;
}

export function parseDuckDuckGoResults(html: string, limit = MAX_SEARCH_RESULTS): WebSearchResultItem[] {
  const items: WebSearchResultItem[] = [];
  const seen = new Set<string>();
  const blocks = html.split(/<div\b[^>]*class="[^"]*\bresult\b[^"]*"[^>]*>/i).slice(1);
  for (const block of blocks) {
    const linkMatch = block.match(/<a\b[^>]*class="[^"]*\bresult__a\b[^"]*"[^>]*href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/i);
    if (!linkMatch) continue;
    const url = unwrapBingRedirect(decodeHtmlEntities(linkMatch[1]).trim());
    if (!/^https?:\/\//i.test(url) || seen.has(url)) continue;
    const title = stripHtmlTags(linkMatch[2]);
    if (!title) continue;
    const snippetMatch = block.match(/<a\b[^>]*class="[^"]*\bresult__snippet\b[^"]*"[^>]*>([\s\S]*?)<\/a>/i)
      || block.match(/<div\b[^>]*class="[^"]*\bresult__snippet\b[^"]*"[^>]*>([\s\S]*?)<\/div>/i);
    seen.add(url);
    items.push({ title, url, snippet: snippetMatch ? stripHtmlTags(snippetMatch[1]) : '' });
    if (items.length >= limit) break;
  }
  return items;
}

export function parseBaiduSearchResults(html: string, limit = MAX_SEARCH_RESULTS): WebSearchResultItem[] {
  const items: WebSearchResultItem[] = [];
  const seen = new Set<string>();
  const blocks = html.split(/<div\b[^>]*class="[^"]*\bc-container\b[^"]*"[^>]*>/i).slice(1);
  for (const block of blocks) {
    const linkMatch = block.match(/<h3[^>]*>[\s\S]*?<a\b[^>]*href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/i);
    if (!linkMatch) continue;
    const url = decodeHtmlEntities(linkMatch[1]).trim();
    if (!/^https?:\/\//i.test(url) || seen.has(url)) continue;
    const title = stripHtmlTags(linkMatch[2]);
    if (!title) continue;
    const snippetMatch = block.match(/<span\b[^>]*class="[^"]*\bcontent-right_[^"]*"[^>]*>([\s\S]*?)<\/span>/i)
      || block.match(/<div\b[^>]*class="[^"]*\bc-abstract\b[^"]*"[^>]*>([\s\S]*?)<\/div>/i);
    seen.add(url);
    items.push({ title, url, snippet: snippetMatch ? stripHtmlTags(snippetMatch[1]) : '' });
    if (items.length >= limit) break;
  }
  return items;
}

export function parseBingSearchResults(html: string, limit = MAX_SEARCH_RESULTS): WebSearchResultItem[] {
  const items: WebSearchResultItem[] = [];
  const seen = new Set<string>();
  const blocks = html.split(/<li\b[^>]*class="[^"]*\bb_algo\b[^"]*"[^>]*>/i).slice(1);

  for (const block of blocks) {
    const endIdx = block.search(/<\/li>\s*(?:<li\b|<\/ol>)/i);
    const segment = endIdx >= 0 ? block.slice(0, endIdx) : block.slice(0, 6000);
    const linkMatch = segment.match(/<h2[^>]*>[\s\S]*?<a\b[^>]*href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/i);
    if (!linkMatch) continue;

    const rawHref = decodeHtmlEntities(linkMatch[1]).trim();
    const url = unwrapBingRedirect(rawHref);
    if (!/^https?:\/\//i.test(url) || seen.has(url)) continue;
    const title = stripHtmlTags(linkMatch[2]);
    if (!title) continue;

    const snippetMatch =
      segment.match(/<div\b[^>]*class="[^"]*\bb_caption\b[^"]*"[^>]*>[\s\S]*?<p[^>]*>([\s\S]*?)<\/p>/i) ||
      segment.match(/<p\b[^>]*class="[^"]*\bb_lineclamp\d*\b[^"]*"[^>]*>([\s\S]*?)<\/p>/i) ||
      segment.match(/<p[^>]*>([\s\S]*?)<\/p>/i);
    const snippet = snippetMatch ? stripHtmlTags(snippetMatch[1]) : '';

    seen.add(url);
    items.push({ title, url, snippet });
    if (items.length >= limit) break;
  }

  return items;
}

export function parseGenericSearchLinks(html: string, baseUrl: string, limit = MAX_SEARCH_RESULTS): WebSearchResultItem[] {
  const items: WebSearchResultItem[] = [];
  const seen = new Set<string>();
  const baseOrigin = new URL(baseUrl).origin;
  const anchorRegex = /<a\b[^>]*href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/gi;
  let match: RegExpExecArray | null;
  while ((match = anchorRegex.exec(html)) !== null) {
    const rawHref = decodeHtmlEntities(match[1]).trim();
    if (!rawHref || rawHref.startsWith('#') || rawHref.startsWith('javascript:')) continue;
    let resolved: string;
    try {
      resolved = unwrapBingRedirect(new URL(rawHref, baseUrl).href);
    } catch {
      continue;
    }
    if (!/^https?:\/\//i.test(resolved)) continue;
    try {
      if (new URL(resolved).origin === baseOrigin) continue;
    } catch {
      continue;
    }
    const title = stripHtmlTags(match[2]);
    if (title.length < 4 || seen.has(resolved)) continue;
    seen.add(resolved);
    items.push({ title, url: resolved, snippet: '' });
    if (items.length >= limit) break;
  }
  return items;
}

async function readBoundedText(response: Response, maxBytes: number, signal: AbortSignal): Promise<string> {
  const contentLength = Number(response.headers.get('content-length') || 0);
  if (Number.isFinite(contentLength) && contentLength > maxBytes) {
    throw new Error(`响应体过大（>${Math.round(maxBytes / 1024)} KiB），请改用浏览器工具查看`);
  }
  if (!response.body) return '';
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    while (true) {
      signal.throwIfAborted();
      const { done, value } = await reader.read();
      if (done) break;
      if (!value) continue;
      total += value.byteLength;
      if (total > maxBytes) {
        const keep = value.byteLength - (total - maxBytes);
        if (keep > 0) chunks.push(value.subarray(0, keep));
        await reader.cancel().catch(() => {});
        break;
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  return Buffer.concat(chunks).toString('utf8');
}

function combinedSignal(outer: AbortSignal, timeoutMs = DEFAULT_FETCH_TIMEOUT_MS) {
  const controller = new AbortController();
  const onAbort = () => controller.abort(outer.reason);
  if (outer.aborted) controller.abort(outer.reason);
  else outer.addEventListener('abort', onAbort, { once: true });
  let timer:ReturnType<typeof setTimeout>|undefined;
  const pause=()=>clearTimeout(timer);
  return {
    signal: controller.signal,
    pause,
    start:()=>{timer=setTimeout(()=>controller.abort(Object.assign(new Error('请求超时'),{code:'WEB_TIMEOUT'})),timeoutMs);},
    cleanup: () => {
      pause();
      outer.removeEventListener('abort', onAbort);
    },
  };
}

const MAX_REDIRECTS = 5;
const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308]);

export type FetchImpl = typeof fetch;

export async function fetchWithAuthorizedRedirects(
  initialUrl: string,
  headers: Record<string, string>,
  authorize: AuthorizeFn,
  signal: AbortSignal,
  initialDetail: string,
  fetchImpl: FetchImpl = fetch,
  maxRedirects = MAX_REDIRECTS,
): Promise<{ response: Response; finalUrl: string; reqSignal: AbortSignal; cleanup: () => void }> {
  const { signal: reqSignal, cleanup, pause, start } = combinedSignal(signal);
  let currentUrl = initialUrl;
  try {
    for (let hop = 0; ; hop += 1) {
      let parsed: URL;
      try {
        parsed = new URL(currentUrl);
      } catch {
        throw new Error('无效跳转地址');
      }
      if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
        throw new Error('仅支持 HTTP(S) 协议请求');
      }
      pause();
      await authorize(`web:${parsed.origin}`, hop === 0 ? initialDetail : parsed.href);
      signal.throwIfAborted();
      reqSignal.throwIfAborted();
      start();

      const response = await bounded(
        fetchImpl(parsed.href, {
          headers,
          redirect: 'manual',
          signal: reqSignal,
        }),
        reqSignal,
      );
      if (!REDIRECT_STATUSES.has(response.status)) {
        return { response, finalUrl: response.url || parsed.href, reqSignal, cleanup };
      }
      const location = response.headers.get('location');
      void response.body?.cancel().catch(() => {});
      if (!location) {
        return { response, finalUrl: response.url || parsed.href, reqSignal, cleanup };
      }
      if (hop >= maxRedirects) {
        throw new Error(`重定向次数超过上限（最多 ${maxRedirects} 次）`);
      }
      try {
        currentUrl = new URL(location, parsed.href).href;
      } catch {
        throw new Error('无效跳转地址');
      }
    }
  } catch (error) {
    cleanup();
    throw error;
  }
}

export async function runWebSearch(
  queryInput: unknown,
  authorize: AuthorizeFn,
  signal: AbortSignal,
  fetchImpl: FetchImpl = fetch,
): Promise<WebSearchResponse> {
  if (typeof queryInput !== 'string' || !queryInput.trim()) {
    throw new Error('请输入搜索词');
  }
  const query = queryInput.trim();
  const engine = currentSearchEngine().engine;
  const targetUrl = searchURL(query);

  const { response, finalUrl, reqSignal, cleanup } = await fetchWithAuthorizedRedirects(
    targetUrl,
    {
      'User-Agent': USER_AGENT,
      Accept: 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.8',
      'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    },
    authorize,
    signal,
    `后台搜索 · ${query}\n${targetUrl}`,
    fetchImpl,
  );
  try {
    signal.throwIfAborted();

    if (!response.ok) {
      return {
        query,
        engine,
        searchUrl: finalUrl,
        results: [],
        httpStatus: response.status,
        note: `搜索引擎返回 HTTP ${response.status}（可能触发限流或反爬拦截），如需继续可改用 browser_search 或直接抓取目标官网。`,
      };
    }
    const html = await bounded(readBoundedText(response, MAX_FETCH_BYTES, reqSignal), reqSignal);
    let results = engine === 'baidu'
      ? parseBaiduSearchResults(html, MAX_SEARCH_RESULTS)
      : engine === 'duckduckgo'
        ? parseDuckDuckGoResults(html, MAX_SEARCH_RESULTS)
        : parseBingSearchResults(html, MAX_SEARCH_RESULTS);
    if (!results.length && engine !== 'bing') {
      results = parseBingSearchResults(html, MAX_SEARCH_RESULTS);
    }
    if (!results.length) {
      results = parseGenericSearchLinks(html, finalUrl, MAX_SEARCH_RESULTS);
    }
    const note = results.length
      ? undefined
      : '后台检索未解析到结构化搜索结果（可能触发站点反爬或需要 JS 渲染），如需继续可改用 browser_search。';
    return { query, engine, searchUrl: finalUrl, results, ...(note ? { note } : {}) };
  } finally {
    cleanup();
  }
}

export async function runWebFetch(
  args: { url?: unknown; maxChars?: unknown },
  authorize: AuthorizeFn,
  signal: AbortSignal,
  fetchImpl: FetchImpl = fetch,
): Promise<WebFetchResponse> {
  if (typeof args?.url !== 'string' || !args.url.trim()) {
    throw new Error('请输入要抓取的 HTTP(S) 网址');
  }
  let parsed: URL;
  try {
    parsed = new URL(args.url.trim());
  } catch {
    throw Object.assign(new Error('无效网址'), {code: 'WEB_INVALID_URL'});
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw Object.assign(new Error('web_fetch 仅支持 HTTP(S) 网址'), {code: 'WEB_INVALID_URL'});
  }

  const maxChars =
    typeof args.maxChars === 'number' && Number.isFinite(args.maxChars)
      ? Math.max(500, Math.min(50_000, Math.floor(args.maxChars)))
      : DEFAULT_MAX_CHARS;

  const { response, finalUrl, reqSignal, cleanup } = await fetchWithAuthorizedRedirects(
    parsed.href,
    {
      'User-Agent': USER_AGENT,
      Accept: 'text/html,application/xhtml+xml,application/json,text/plain;q=0.9,*/*;q=0.8',
      'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
    },
    authorize,
    signal,
    `后台读取网页\n${parsed.href}`,
    fetchImpl,
  );
  try {
    signal.throwIfAborted();

    const contentType = (response.headers.get('content-type') || 'text/plain').split(';')[0].trim().toLowerCase();
    if (
      !contentType.startsWith('text/') &&
      !contentType.includes('json') &&
      !contentType.includes('xml') &&
      !contentType.includes('xhtml') &&
      !contentType.includes('javascript')
    ) {
      if (!response.ok) return {url: finalUrl, status: response.status, contentType, title: '', text: '', truncated: false};
      throw Object.assign(new Error(`不支持的内容类型 ${contentType}，如需查看请改用 browser_open`), {code: 'WEB_UNSUPPORTED_CONTENT'});
    }

    const raw = await bounded(readBoundedText(response, MAX_FETCH_BYTES, reqSignal), reqSignal);
    let title = '';
    let text = raw;
    if (contentType.includes('html')) {
      const extracted = htmlToReadableText(raw);
      title = extracted.title;
      text = extracted.text;
    } else if (contentType.includes('json')) {
      try {
        text = JSON.stringify(JSON.parse(raw), null, 2);
      } catch {
        // Keep raw JSON text if malformed
      }
    }

    const truncated = text.length > maxChars;
    return {
      url: finalUrl,
      status: response.status,
      contentType,
      title,
      text: truncated ? text.slice(0, maxChars) : text,
      truncated,
    };
  } finally {
    cleanup();
  }
}
