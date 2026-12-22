import { bounded } from './control.js';
import { fetchWeb, fetchResponseState, filterSearchResults, htmlToReadableMarkdown, searchWeb, unwrapSearchRedirect } from './web-tools.js';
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
        /* Return original HTTP search result if background browser fallback fails. */
      }
    }
    return { handled: true, result: 'results' in res ? { ...res, searchStatus: res.httpStatus ? 'failed' : res.results.length ? 'found' : 'empty' } : res };
  }
  if (name === 'web_fetch') {
    const res = await fetchWeb(args, authorize, signal, undefined, {
      assertTarget: context.assertWebTarget,
      recordResponse: context.recordWebResponse,
    });
    if (res && !('items' in res) && res.contentStatus === 'needs_render' && res.url && host.tabs && typeof host.tabs.create === 'function') {
      try {
        const workId = host.ensureWorkTab(context);
        const workTab = host.tabs.get(workId);
        const nav = await host.navigateWithMetadata(workId, res.url, signal, new URL(res.url).origin, context.assertWebTarget);
        const html = (await evalRenderedPage(
          host,
          workId,
          '() => document.documentElement ? document.documentElement.outerHTML : ""',
          signal,
          context,
        )) as string;
        if (typeof html === 'string' && html.length > 0) {
          const rendered = htmlToReadableMarkdown(html, nav.url || res.url);
          const response = workTab.lastMainResponse;
          const currentResponse = response?.revision === nav.revision ? response : undefined;
          if (currentResponse) context.recordWebResponse?.(res.url, nav.url, currentResponse.statusCode);
          if (currentResponse && (currentResponse.statusCode < 200 || currentResponse.statusCode >= 300)) {
            return {
              handled: true,
              result: {
                ...res,
                url: nav.url,
                status: currentResponse.statusCode,
                ...fetchResponseState(currentResponse.statusCode),
                text: '',
                needsBrowserRender: false,
              },
            };
          }
          if (rendered.text.length > res.text.length) {
            const maxChars =
              typeof args?.maxChars === 'number' && Number.isFinite(args.maxChars)
                ? Math.max(500, Math.min(50_000, Math.floor(args.maxChars)))
                : 16_000;
            const truncated = rendered.text.length > maxChars;
            return {
              handled: true,
              result: {
                url: nav.url || res.url,
                status: currentResponse?.statusCode ?? res.status,
                contentStatus: 'usable',
                retryable: false,
                contentType: res.contentType,
                title: rendered.title || nav.title || res.title,
                text: truncated ? rendered.text.slice(0, maxChars) : rendered.text,
                truncated,
                rendered: true,
              },
            };
          }
        }
      } catch {
        /* Return original HTTP fetch result if background browser render fails. */
      }
    }
    if (res && 'items' in res && Array.isArray(res.items)) {
      for (const item of res.items) {
        if (item?.result && 'needsBrowserRender' in item.result) delete item.result.needsBrowserRender;
      }
    } else if (res && 'needsBrowserRender' in res) {
      delete res.needsBrowserRender;
    }
    return { handled: true, result: res };
  }
  return { handled: false };
}
