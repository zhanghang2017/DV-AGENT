import { bounded } from './control.js';
import { type WebFetchResponse, looksLikeSpaShell, classifyHttpResponse, fetchWeb, filterSearchResults, htmlToReadableMarkdown, searchWeb, unwrapSearchRedirect } from './web-tools.js';
import type { BrowserRunContext, BrowserToolsHost } from './browser-tools.js';

export function handoffPageUrl(raw: string): string {
  try {
    const url = new URL(raw);
    if (url.protocol === 'http:' || url.protocol === 'https:') return url.origin + url.pathname;
  } catch {}
  return '';
}

async function evalRenderedPage(
  host: BrowserToolsHost,
  workId: string,
  fnScript: string,
  signal: AbortSignal,
  context: BrowserRunContext,
): Promise<any> {
  if (context.evaluateInTab) {
    return context.evaluateInTab(workId, fnScript, signal);
  }
  const workTab = host.tabs.get(workId);
  return bounded(
    workTab.view.webContents.executeJavaScriptInIsolatedWorld(999, [{ code: `(${fnScript})()` }]),
    signal,
  );
}

export async function executeWebAndNavigationTool(
  host: BrowserToolsHost,
  name: string,
  args: any,
  _target: { tabId: string },
  authorize: (scope: string, detail: string, options?: { critical?: boolean }) => Promise<void>,
  signal: AbortSignal,
  context: BrowserRunContext,
): Promise<{ handled: true; result: any } | { handled: false }> {
  if (name === 'web_search') {
    const res = await searchWeb(args, authorize, signal);
    if ('results' in res && !res.httpStatus && !res.results.length && typeof args?.query === 'string' && host.tabs && typeof host.tabs.create === 'function') {
      try {
        const workId = host.ensureWorkTab(context);
        const nav = await host.navigateWithMetadata(workId, res.searchUrl, signal, new URL(res.searchUrl).origin);
        const extracted = (await evalRenderedPage(
          host,
          workId,
          `() => {
            const items=[];const seen=new Set();
            for(const li of document.querySelectorAll('li.b_algo,.c-container,.result')){
              const a=li.querySelector('h2 a,h3 a,a.result__a');if(!a)continue;
              const href=a.href||'';if(!/^https?:\\/\\//i.test(href)||seen.has(href))continue;
              const title=(a.innerText||a.textContent||'').replace(/\\s+/g,' ').trim();if(!title)continue;
              const sn=li.querySelector('.b_caption p,.b_lineclamp2,.c-abstract,.result__snippet,p');
              seen.add(href);items.push({title,url:href,snippet:sn?(sn.innerText||sn.textContent||'').replace(/\\s+/g,' ').trim():''});
              if(items.length>=10)break;
            }
            return items;
          }`,
          signal,
          context,
        )) as Array<{ title: string; url: string; snippet: string }>;
        if (Array.isArray(extracted) && extracted.length) {
          const normalized = extracted.map((it) => ({ ...it, url: unwrapSearchRedirect(it.url) }));
          const filtered = filterSearchResults(normalized, typeof args?.domain === 'string' ? args.domain : undefined, res.query);
          if (filtered.length) return { handled: true, result: { searchStatus: 'found', query: res.query, engine: res.engine + ':browser', searchUrl: nav.url, results: filtered } };
        }
      } catch {
        signal.throwIfAborted();
        /* Return original HTTP search result if background browser fallback fails. */
      }
    }
    return { handled: true, result: 'results' in res ? { ...res, searchStatus: res.httpStatus ? 'failed' : res.results.length ? 'found' : 'empty' } : res };
  }
  if (name === 'web_fetch') {
    let renderQueue = Promise.resolve();
    async function renderPage(res: WebFetchResponse, maxChars: number, offset: number): Promise<WebFetchResponse> {
      signal.throwIfAborted();
      try {
        const workId = host.ensureWorkTab(context);
        const workTab = host.tabs.get(workId);
        const nav = await host.navigateWithMetadata(workId, res.url, signal, new URL(res.url).origin, context.assertWebTarget);
        const response = workTab.lastMainResponse;
        const currentResponse = response?.revision === nav.revision ? response : undefined;
        if (currentResponse) context.recordWebResponse?.(res.url, nav.url, currentResponse.statusCode);
        if (currentResponse && (currentResponse.statusCode < 200 || currentResponse.statusCode >= 300)) {
          return {
            ...res,
            url: nav.url,
            status: currentResponse.statusCode,
            ...classifyHttpResponse(currentResponse.statusCode),
            text: '',
            needsBrowserRender: false,
          };
        }
        const html = (await evalRenderedPage(
          host,
          workId,
          `async () => {
            const text = () => document.body?.innerText?.trim() || '';
            if (text().length < 220) {
              const initial = text();
              await new Promise(resolve => {
                const observer = new MutationObserver(() => { if (text() !== initial) finish(); });
                const timer = setTimeout(finish, 1500);
                function finish() { observer.disconnect(); clearTimeout(timer); resolve(); }
                observer.observe(document.documentElement, { childList: true, subtree: true, characterData: true });
              });
            }
            return document.documentElement.outerHTML;
          }`,
          signal,
          context,
        )) as string;
        if (typeof html === 'string' && html.length > 0) {
          const rendered = htmlToReadableMarkdown(html, nav.url || res.url);
          if (rendered.text.trim() && (rendered.text.length > (res.totalChars ?? res.text.length) || !looksLikeSpaShell(html, rendered.text.length))) {
            const start = Math.min(offset, rendered.text.length);
            const truncated = start + maxChars < rendered.text.length;
            const status = currentResponse?.statusCode ?? res.status;
            return {
              url: nav.url || res.url,
              status,
              ...classifyHttpResponse(status),
              contentStatus: 'usable',
              retryable: false,
              recovery: truncated
                ? { retryable: false, nextAction: 'paginate', reason: '内容已截断，可通过 offset 分段读取剩余内容', executed: true }
                : { retryable: false, nextAction: 'none', reason: '内容可用', executed: true },
              contentType: res.contentType,
              title: rendered.title || nav.title || res.title,
              text: rendered.text.slice(start, start + maxChars),
              totalChars: rendered.text.length,
              offset: start,
              truncated,
              rendered: true,
            };
          }
        }
      } catch {
        signal.throwIfAborted();
      }
      return {
        ...res,
        recovery: { retryable: false, nextAction: 'adjust_query', reason: '后台渲染未取得可用正文', executed: true },
      };
    }
    const res = await fetchWeb(args, authorize, signal, undefined, {
      assertTarget: context.assertWebTarget,
      recordResponse: context.recordWebResponse,
      recordNetworkError: context.recordWebNetworkError,
      recordSuccess: context.recordWebSuccess,
      renderPage(page, limit, offset) {
        const result = renderQueue.then(() => renderPage(page, limit, offset));
        renderQueue = result.then(() => {}, () => {});
        return result;
      },
    });
    if (res && typeof res === 'object' && 'items' in res && Array.isArray((res as any).items)) {
      for (const item of (res as any).items) {
        if (item?.result && 'needsBrowserRender' in item.result) delete item.result.needsBrowserRender;
      }
    } else if (res && typeof res === 'object' && 'needsBrowserRender' in res) {
      delete (res as any).needsBrowserRender;
    }
    return { handled: true, result: res };
  }
  return { handled: false };
}
