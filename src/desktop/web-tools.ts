import { bounded } from './control.js';
import { currentSearchEngine, searchURL, type SearchEngineId } from './search-url.js';
import {
  decodeHtmlEntities,
  htmlToReadableMarkdown,
  htmlToReadableText,
  looksLikeSpaShell,
  stripHtmlTags,
} from './web-extract.js';
import {
  extractTargetDomain,
  filterSearchResults,
  matchesSearchDomain,
  parseBaiduSearchResults,
  parseBingSearchResults,
  parseDuckDuckGoResults,
  parseGenericSearchLinks,
  unwrapSearchRedirect,
  type WebSearchResultItem,
} from './web-search-parsers.js';

export {
  decodeHtmlEntities,
  extractTargetDomain,
  filterSearchResults,
  htmlToReadableMarkdown,
  htmlToReadableText,
  looksLikeSpaShell,
  matchesSearchDomain,
  parseBaiduSearchResults,
  parseBingSearchResults,
  parseDuckDuckGoResults,
  parseGenericSearchLinks,
  stripHtmlTags,
  unwrapSearchRedirect,
  type WebSearchResultItem,
};

const USER_AGENT =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36';
const DEFAULT_FETCH_TIMEOUT_MS = 15_000;
const MAX_FETCH_BYTES = 2 * 1024 * 1024;
const DEFAULT_MAX_CHARS = 16_000;
const MAX_SEARCH_RESULTS = 10;
const MAX_BATCH_ITEMS = 5;
const MAX_BATCH_CONCURRENCY = 3;

export interface WebSearchResponse {
  query: string;
  engine: string;
  searchUrl: string;
  results: WebSearchResultItem[];
  answer?: string;
  httpStatus?: number;
  note?: string;
}

export type WebContentStatus = 'usable' | 'empty' | 'needs_render' | 'blocked' | 'rate_limited' | 'failed';

export function fetchResponseState(status: number, headers?: Headers): {
  contentStatus: WebContentStatus; retryable: boolean; retryAfterMs?: number;
} {
  if (status === 401 || status === 403) return {contentStatus: 'blocked', retryable: false};
  if (status === 429) {
    const retryAfter = headers?.get('retry-after');
    const delay = retryAfter && (/^\d+$/.test(retryAfter) ? Number(retryAfter) * 1000 : Date.parse(retryAfter) - Date.now());
    return {contentStatus: 'rate_limited', retryable: true,
      ...(typeof delay === 'number' && Number.isFinite(delay) ? {retryAfterMs: Math.max(0, delay)} : {})};
  }
  if (status < 200 || status >= 300) return {contentStatus: 'failed', retryable: status >= 500};
  return {contentStatus: 'usable', retryable: false};
}

interface FetchPolicy {
  assertTarget?: (url: string) => void;
  recordResponse?: (requested: string, actual: string, status: number, retryAfterMs?: number) => void;
}

export interface WebFetchResponse {
  url: string;
  status: number;
  contentType: string;
  contentStatus: WebContentStatus;
  retryable: boolean;
  retryAfterMs?: number;
  title: string;
  text: string;
  truncated: boolean;
  totalChars?: number;
  offset?: number;
  needsBrowserRender?: boolean;
}

type AuthorizeFn = (scope: string, detail: string) => Promise<void>;

function batchFailure(error: unknown) {
  const message = error instanceof Error ? error.message : String(error);
  const code = (error as {code?: string} | null)?.code;
  if (code === 'WEB_AUTH_DENIED') return {code: 'permission_denied', message};
  if (code === 'WEB_UNSUPPORTED_CONTENT') return {code: 'unsupported_content', message};
  if (code === 'WEB_TARGET_BLOCKED') return {code: 'access_blocked', message};
  if (code === 'WEB_TARGET_RATE_LIMITED') return {code: 'rate_limited', message};
  if (code === 'WEB_SOURCE_OUT_OF_SCOPE') return {code: 'source_out_of_scope', message};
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

export interface SearchProviderConfig {
  enabled?: boolean;
  provider: 'bocha' | 'tavily' | 'serper' | 'searxng';
  apiKey?: string;
  baseUrl?: string;
}

let configuredSearchProvider: SearchProviderConfig | null = null;

export function configureSearchProvider(config: SearchProviderConfig | null) {
  configuredSearchProvider = config;
}

function activeSearchProvider(): SearchProviderConfig | null {
  if (configuredSearchProvider) {
    if (configuredSearchProvider.enabled === false) return null;
    if (configuredSearchProvider.provider === 'searxng') {
      return configuredSearchProvider.baseUrl?.trim() ? configuredSearchProvider : null;
    }
    return configuredSearchProvider.apiKey?.trim() ? configuredSearchProvider : null;
  }
  const rawProvider = (process.env.DV_SEARCH_PROVIDER || '').trim().toLowerCase();
  const apiKey = (process.env.DV_SEARCH_API_KEY || '').trim();
  const searxUrl = (process.env.DV_SEARXNG_URL || '').trim();
  if (rawProvider === 'searxng' || (!rawProvider && searxUrl)) {
    return searxUrl ? { provider: 'searxng', baseUrl: searxUrl, ...(apiKey ? { apiKey } : {}) } : null;
  }
  if ((rawProvider === 'bocha' || rawProvider === 'tavily' || rawProvider === 'serper') && apiKey) {
    return { provider: rawProvider, apiKey };
  }
  if (!rawProvider && apiKey) {
    if (process.env.BOCHA_API_KEY) return { provider: 'bocha', apiKey: process.env.BOCHA_API_KEY };
    if (process.env.TAVILY_API_KEY) return { provider: 'tavily', apiKey: process.env.TAVILY_API_KEY };
    if (process.env.SERPER_API_KEY) return { provider: 'serper', apiKey: process.env.SERPER_API_KEY };
  }
  return null;
}

export function searchWeb(
  args: { query?: unknown; queries?: unknown; domain?: unknown },
  authorize: AuthorizeFn,
  signal: AbortSignal,
  fetchImpl: FetchImpl = fetch,
) {
  const domain = typeof args.domain === 'string' && args.domain.trim() ? args.domain.trim() : undefined;
  if (args.queries === undefined) return runWebSearch({ query: args.query, domain }, authorize, signal, fetchImpl);
  if (args.query !== undefined) throw new Error('query 和 queries 只能指定一个');
  return runBatch(args.queries, signal, query => runWebSearch({ query, domain }, authorize, signal, fetchImpl), result =>
    result.httpStatus ? httpFailure(result.httpStatus) : result.results.length ? undefined :
      {code: 'no_results', message: result.note ?? '没有搜索结果'});
}

function projectJsonValue(value: unknown, tree: Record<string, any>): unknown {
  if (Array.isArray(value)) {
    return value.map(item => projectJsonValue(item, tree));
  }
  if (!value || typeof value !== 'object') {
    return value;
  }
  const src = value as Record<string, unknown>;
  const out: Record<string, unknown> = {};
  for (const [key, sub] of Object.entries(tree)) {
    if (!Object.prototype.hasOwnProperty.call(src, key)) continue;
    out[key] = sub === true ? src[key] : projectJsonValue(src[key], sub);
  }
  return out;
}

function projectJsonFields(value: unknown, rawPaths: unknown): unknown {
  if (!Array.isArray(rawPaths)) return value;
  const paths = rawPaths.filter((p): p is string => typeof p === 'string' && p.trim().length > 0).slice(0, 20);
  if (!paths.length) return value;
  const tree: Record<string, any> = {};
  for (const path of paths) {
    const parts = path.trim().split('.').filter(Boolean);
    if (!parts.length) continue;
    let node = tree;
    for (let i = 0; i < parts.length; i++) {
      const part = parts[i];
      if (i === parts.length - 1) {
        node[part] = true;
      } else {
        if (!node[part] || node[part] === true) node[part] = {};
        node = node[part];
      }
    }
  }
  return Object.keys(tree).length ? projectJsonValue(value, tree) : value;
}

export function fetchWeb(args: {url?: unknown; urls?: unknown; maxChars?: unknown; offset?: unknown; jsonFields?: unknown}, authorize: AuthorizeFn, signal: AbortSignal, fetchImpl: FetchImpl = fetch, policy?: FetchPolicy) {
  if (args.urls === undefined) return runWebFetch(args, authorize, signal, fetchImpl, policy);
  if (args.url !== undefined) throw new Error('url 和 urls 只能指定一个');
  if (typeof args.offset === 'number' && Number.isFinite(args.offset) && args.offset > 0) {
    throw new Error('批量模式不支持 offset，请改用单 url 分段读取');
  }
  // Keep the entire batch within the normal single-page response ceiling.
  const requested = typeof args.maxChars === 'number' && Number.isFinite(args.maxChars) ? args.maxChars : DEFAULT_MAX_CHARS;
  const maxChars = Math.min(requested, 10_000);
  return runBatch(args.urls, signal, url => runWebFetch({url, maxChars, jsonFields: args.jsonFields}, authorize, signal, fetchImpl, policy), result =>
    result.status >= 400 ? httpFailure(result.status) : undefined);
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
  assertTarget?: (url: string) => void,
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
      assertTarget?.(parsed.href);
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

function applyDomainToQuery(query: string, domain?: string): string {
  if (!domain) return query;
  const cleanDomain = domain.replace(/^https?:\/\//i, '').replace(/\/.*$/, '').trim();
  if (!cleanDomain || /\bsite:\S+/i.test(query)) return query;
  return `site:${cleanDomain} ${query}`;
}

async function searchViaProvider(
  providerCfg: SearchProviderConfig,
  query: string,
  domain: string | undefined,
  authorize: AuthorizeFn,
  signal: AbortSignal,
  fetchImpl: FetchImpl,
): Promise<{ result: WebSearchResponse | null; errorNote?: string }> {
  const scopedQuery = applyDomainToQuery(query, domain);
  const cleanDomain = domain?.replace(/^https?:\/\//i, '').replace(/\/.*$/, '').trim();
  let endpoint = '';
  let init: RequestInit = {};

  if (providerCfg.provider === 'bocha') {
    endpoint = 'https://api.bochaai.com/v1/web-search';
    init = {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${providerCfg.apiKey}` },
      body: JSON.stringify({ query: scopedQuery, count: MAX_SEARCH_RESULTS, summary: true }),
    };
  } else if (providerCfg.provider === 'tavily') {
    endpoint = 'https://api.tavily.com/search';
    init = {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        api_key: providerCfg.apiKey,
        query,
        max_results: MAX_SEARCH_RESULTS,
        include_answer: true,
        ...(cleanDomain ? { include_domains: [cleanDomain] } : {}),
      }),
    };
  } else if (providerCfg.provider === 'serper') {
    endpoint = 'https://google.serper.dev/search';
    init = {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-API-KEY': providerCfg.apiKey || '' },
      body: JSON.stringify({ q: scopedQuery, num: MAX_SEARCH_RESULTS }),
    };
  } else if (providerCfg.provider === 'searxng' && providerCfg.baseUrl) {
    const base = providerCfg.baseUrl.replace(/\/$/, '');
    endpoint = `${base}/search?q=${encodeURIComponent(scopedQuery)}&format=json`;
    init = { method: 'GET', headers: { Accept: 'application/json' } };
  } else {
    return { result: null };
  }

  await authorize(`web:${new URL(endpoint).origin}`, `结构化搜索 (${providerCfg.provider}) · ${scopedQuery}`);
  const { signal: reqSignal, cleanup } = combinedSignal(signal);
  try {
    const response = await bounded(fetchImpl(endpoint, { ...init, signal: reqSignal }), reqSignal);
    if (!response.ok) {
      return { result: null, errorNote: `Search Provider (${providerCfg.provider}) 返回 HTTP ${response.status}，已回退默认网页解析。` };
    }
    const data = await bounded(response.json(), reqSignal) as any;
    let items: WebSearchResultItem[] = [];
    let answer = '';
    if (providerCfg.provider === 'bocha') {
      const list = data?.data?.webPages?.value ?? data?.webPages?.value ?? [];
      items = (Array.isArray(list) ? list : []).slice(0, MAX_SEARCH_RESULTS).map((x: any) => ({
        title: String(x?.name || x?.title || '').trim(),
        url: String(x?.url || '').trim(),
        snippet: String(x?.summary || x?.snippet || '').trim(),
      })).filter((x: WebSearchResultItem) => x.url && x.title);
    } else if (providerCfg.provider === 'tavily') {
      answer = typeof data?.answer === 'string' ? data.answer.trim() : '';
      const list = data?.results ?? [];
      items = (Array.isArray(list) ? list : []).slice(0, MAX_SEARCH_RESULTS).map((x: any) => ({
        title: String(x?.title || '').trim(),
        url: String(x?.url || '').trim(),
        snippet: String(x?.content || '').trim(),
      })).filter((x: WebSearchResultItem) => x.url && x.title);
    } else if (providerCfg.provider === 'serper') {
      const list = data?.organic ?? [];
      items = (Array.isArray(list) ? list : []).slice(0, MAX_SEARCH_RESULTS).map((x: any) => ({
        title: String(x?.title || '').trim(),
        url: String(x?.link || '').trim(),
        snippet: String(x?.snippet || '').trim(),
      })).filter((x: WebSearchResultItem) => x.url && x.title);
    } else if (providerCfg.provider === 'searxng') {
      const list = data?.results ?? [];
      items = (Array.isArray(list) ? list : []).slice(0, MAX_SEARCH_RESULTS).map((x: any) => ({
        title: String(x?.title || '').trim(),
        url: String(x?.url || '').trim(),
        snippet: String(x?.content || '').trim(),
      })).filter((x: WebSearchResultItem) => x.url && x.title);
    }
    if (!items.length && !answer) return { result: null, errorNote: `Search Provider (${providerCfg.provider}) 未返回有效结果，已回退默认网页解析。` };
    return {
      result: {
        query: scopedQuery,
        engine: providerCfg.provider,
        searchUrl: endpoint,
        results: items,
        ...(answer ? { answer } : {}),
      },
    };
  } catch (error) {
    return {
      result: null,
      errorNote: `Search Provider (${providerCfg.provider}) 请求失败（${error instanceof Error ? error.message : String(error)}），已回退默认网页解析。`,
    };
  } finally {
    cleanup();
  }
}

function engineSearchUrl(engine: SearchEngineId, query: string): string {
  if (engine === 'duckduckgo') {
    return `https://html.duckduckgo.com/html/?q=${encodeURIComponent(query)}`;
  }
  return searchURL(query, engine);
}

export async function runWebSearch(
  queryOrArgs: unknown,
  authorize: AuthorizeFn,
  signal: AbortSignal,
  fetchImpl: FetchImpl = fetch,
): Promise<WebSearchResponse> {
  const rawQuery = typeof queryOrArgs === 'string'
    ? queryOrArgs
    : (queryOrArgs && typeof queryOrArgs === 'object' ? (queryOrArgs as { query?: unknown }).query : undefined);
  const domain = queryOrArgs && typeof queryOrArgs === 'object' && typeof (queryOrArgs as { domain?: unknown }).domain === 'string'
    ? String((queryOrArgs as { domain?: string }).domain).trim() || undefined
    : undefined;

  if (typeof rawQuery !== 'string' || !rawQuery.trim()) {
    throw new Error('请输入搜索词');
  }
  const query = rawQuery.trim();
  const providerCfg = activeSearchProvider();
  let providerNote = '';
  if (providerCfg) {
    const providerRes = await searchViaProvider(providerCfg, query, domain, authorize, signal, fetchImpl);
    if (providerRes.result) return providerRes.result;
    if (providerRes.errorNote) providerNote = providerRes.errorNote;
  }

  const effectiveQuery = applyDomainToQuery(query, domain);
  const primaryEngine = currentSearchEngine().engine;
  const candidates: SearchEngineId[] = [];
  for (const e of [primaryEngine, 'bing', 'duckduckgo', 'baidu'] as SearchEngineId[]) {
    if (!candidates.includes(e)) candidates.push(e);
  }

  let lastResponse: WebSearchResponse | null = null;
  for (const engine of candidates) {
    signal.throwIfAborted();
    const targetUrl = engineSearchUrl(engine, effectiveQuery);
    const { response, finalUrl, reqSignal, cleanup } = await fetchWithAuthorizedRedirects(
      targetUrl,
      {
        'User-Agent': USER_AGENT,
        Accept: 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
      },
      authorize,
      signal,
      `后台搜索 · ${effectiveQuery}\n${targetUrl}`,
      fetchImpl,
    );
    try {
      signal.throwIfAborted();
      if (!response.ok) {
        lastResponse = {
          query: effectiveQuery,
          engine,
          searchUrl: finalUrl,
          results: [],
          httpStatus: response.status,
          note: `${providerNote ? providerNote + ' ' : ''}搜索引擎返回 HTTP ${response.status}（可能触发限流或反爬拦截），如需继续可用 browser_navigate 打开 searchUrl 并用 browser_snapshot 读取。`,
        };
        continue;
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
      results = filterSearchResults(results, domain, effectiveQuery);
      if (results.length) {
        return { query: effectiveQuery, engine, searchUrl: finalUrl, results };
      }
      lastResponse = {
        query: effectiveQuery,
        engine,
        searchUrl: finalUrl,
        results: [],
        note: `${providerNote ? providerNote + ' ' : ''}后台检索未解析到结构化搜索结果（可能触发站点反爬或需要 JS 渲染），如需继续可用 browser_navigate 打开 searchUrl 并用 browser_snapshot 读取。`,
      };
    } finally {
      cleanup();
    }
  }
  return lastResponse ?? {
    query: effectiveQuery,
    engine: primaryEngine,
    searchUrl: engineSearchUrl(primaryEngine, effectiveQuery),
    results: [],
    note: '后台检索未解析到结构化搜索结果（可能触发站点反爬或需要 JS 渲染）。',
  };
}

export async function runWebFetch(
  args: { url?: unknown; maxChars?: unknown; offset?: unknown; jsonFields?: unknown },
  authorize: AuthorizeFn,
  signal: AbortSignal,
  fetchImpl: FetchImpl = fetch,
  policy?: FetchPolicy,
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
  const offset =
    typeof args.offset === 'number' && Number.isFinite(args.offset) && args.offset > 0
      ? Math.floor(args.offset)
      : 0;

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
    MAX_REDIRECTS,
    policy?.assertTarget,
  );
  try {
    signal.throwIfAborted();

    const contentType = (response.headers.get('content-type') || 'text/plain').split(';')[0].trim().toLowerCase();
    const responseState = fetchResponseState(response.status, response.headers);
    policy?.recordResponse?.(parsed.href, finalUrl, response.status, responseState.retryAfterMs);
    if (!response.ok) {
      await response.body?.cancel().catch(() => {});
      return {url: finalUrl, status: response.status, ...responseState, contentType, title: '', text: '', truncated: false};
    }
    if (
      !contentType.startsWith('text/') &&
      !contentType.includes('json') &&
      !contentType.includes('xml') &&
      !contentType.includes('xhtml') &&
      !contentType.includes('javascript')
    ) {
      await response.body?.cancel().catch(() => {});
      throw Object.assign(new Error('不支持的内容类型 '+contentType), {code: 'WEB_UNSUPPORTED_CONTENT'});
    }

    const raw = await bounded(readBoundedText(response, MAX_FETCH_BYTES, reqSignal), reqSignal);
    let title = '';
    let text = raw;
    let needsBrowserRender = false;
    if (contentType.includes('html')) {
      const extracted = htmlToReadableText(raw, finalUrl);
      title = extracted.title;
      text = extracted.text;
      if (response.ok && looksLikeSpaShell(raw, text.length)) {
        needsBrowserRender = true;
      }
    } else if (contentType.includes('json') && raw.trim()) {
      try {
        const parsedJson = JSON.parse(raw);
        const projected = projectJsonFields(parsedJson, args.jsonFields);
        text = JSON.stringify(projected, null, 2);
      } catch {
        return {url: finalUrl, status: response.status, contentType, contentStatus: 'failed', retryable: false, title: '', text: '', truncated: false};
      }
    }

    const totalChars = text.length;
    const start = Math.min(offset, totalChars);
    const end = Math.min(start + maxChars, totalChars);
    const truncated = end < totalChars;
    return {
      url: finalUrl,
      status: response.status,
      ...responseState,
      contentStatus: needsBrowserRender ? 'needs_render' : text.slice(start, end).trim() ? 'usable' : 'empty',
      contentType,
      title,
      text: text.slice(start, end),
      truncated,
      totalChars,
      offset: start,
      ...(needsBrowserRender ? { needsBrowserRender: true } : {}),
    };
  } finally {
    cleanup();
  }
}
