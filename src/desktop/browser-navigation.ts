import { bounded, precheckError } from './control.js';
import { fetchWeb, fetchResponseState, filterSearchResults, htmlToReadableMarkdown, searchWeb, unwrapSearchRedirect } from './web-tools.js';
import { handoffPageUrl } from './browser-read.js';
import type { BrowserRunContext, BrowserToolsHost } from './browser-tools.js';

export async function executeWebAndNavigationTool(
  host: BrowserToolsHost,
  name: string,
  args: any,
  target: { tabId: string },
  authorize: (scope: string, detail: string, options?: { critical?: boolean }) => Promise<void>,
  signal: AbortSignal,
  context: BrowserRunContext,
): Promise<{ handled: true; result: any } | { handled: false }> {
  if (name === 'web_search') {
    const res = await searchWeb(args, authorize, signal);
    if ('results' in res && !res.httpStatus && !res.results.length && typeof args?.query === 'string' && host.tabs && typeof host.tabs.create === 'function') {
      try {
        const workId = host.ensureWorkTab(context);
        const workTab = host.tabs.get(workId);
        const nav = await host.navigateWithMetadata(workId, res.searchUrl, signal, new URL(res.searchUrl).origin);
        const extracted = (await bounded(
          workTab.view.webContents.executeJavaScriptInIsolatedWorld(999, [
            {
              code: `(() => {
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
          })()`,
            },
          ]),
          signal,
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
        const html = (await bounded(
          workTab.view.webContents.executeJavaScriptInIsolatedWorld(999, [{ code: 'document.documentElement?document.documentElement.outerHTML:""' }]),
          signal,
        )) as string;
        if (typeof html === 'string' && html.length > 0) {
          const rendered = htmlToReadableMarkdown(html, nav.url || res.url);
          const response = workTab.lastMainResponse;
          const currentResponse = response?.revision === nav.revision ? response : undefined;
          if (currentResponse) context.recordWebResponse?.(res.url, nav.url, currentResponse.statusCode);
          if (currentResponse && (currentResponse.statusCode < 200 || currentResponse.statusCode >= 300)) {
            return {
              handled: true,
              result: { ...res, url: nav.url, status: currentResponse.statusCode,
                ...fetchResponseState(currentResponse.statusCode), text: '', needsBrowserRender: false },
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
  if (name === 'browser_tabs') {
    return {
      handled: true,
      result: host.tabs
        .state()
        .filter((tab) => !context.isTabAllowed || context.isTabAllowed(tab.id))
        .map(({ favicon: _favicon, ...tab }) => (context.protectedTabs?.has(tab.id) ? { ...tab, url: handoffPageUrl(tab.url), error: '' } : tab)),
    };
  }
  if (name === 'browser_select') {
    if (context.isTabAllowed && !context.isTabAllowed(args.tabId)) {
      throw precheckError('目标标签页未授权访问；如需读取用户已打开的其他标签页，请由用户通过 @ 显式共享', 'PERMISSION_DENIED');
    }
    host.tabs.get(args.tabId);
    context.claimTab?.(args.tabId);
    if (args.tabId !== target.tabId && host.transfersSize()) await host.clearImages();
    target.tabId = args.tabId;
    return { handled: true, result: { tabId: args.tabId, active: host.tabs.active === args.tabId } };
  }
  if (name === 'browser_open' || name === 'browser_navigate') {
    const { address } = await import('./tabs.js');
    const href = address(String(args.url));
    const origin = new URL(href).origin;
    const strategy = name === 'browser_open' ? 'new' : args.target ?? 'auto';
    const canNavigate = (id: string) => Boolean(context.isAgentTab?.(id)) &&
      !context.protectedTabs?.has(id) && host.tabs.active !== id && host.tabs.get(id).agentWork !== false;
    const show = Boolean(args?.showInTabBar);
    if (!show && strategy === 'current' && !canNavigate(target.tabId)) {
      throw Object.assign(new Error('当前标签页由用户控制，请使用后台工作页'), { code: 'BROWSER_TAB_PROTECTED' });
    }
    context.assertWebTarget?.(href);
    await authorize('web:' + origin, href);
    signal.throwIfAborted();

    const previousTabId = target.tabId;
    let id: string;
    if (strategy === 'new' || show) {
      id = host.tabs.create('', { activate: false, hidden: true, agentWork: true, anonymousWork: !show });
      context.markAgentTab?.(id);
      context.claimTab?.(id);
      if (!show && !host.hasTab(context.workTabId)) context.setWorkTab?.(id);
    } else if (strategy === 'auto' && !canNavigate(target.tabId)) {
      id = host.ensureWorkTab(context);
    } else {
      id = target.tabId;
    }
    await host.clearImages(id);
    signal.throwIfAborted();
    if (!canNavigate(id)) {
      throw Object.assign(new Error('目标标签页已由用户控制'), { code: 'BROWSER_TAB_PROTECTED' });
    }
    const navigation = await host.navigateWithMetadata(id, href, signal, origin, context.assertWebTarget);
    signal.throwIfAborted();
    const tab = host.tabs.get(id);
    const response = tab.lastMainResponse;
    if (response?.revision === navigation.revision) {
      context.recordWebResponse?.(href, navigation.url, response.statusCode);
    }
    const result = await host.navigationResult(navigation, signal, context);
    if (show) {
      host.tabs.publishBackground(id);
      context.releaseAgentTab?.(id);
    } else {
      target.tabId = id;
    }
    return {
      handled: true,
      result: {
        ...result, active: false,
        ...(show ? { userTab: true } : {}),
        ...(!show && id !== previousTabId ? { routedToWorkTab: true } : {}),
        ...(response?.revision === navigation.revision ? { status: response.statusCode, ...fetchResponseState(response.statusCode) } : {}),
      },
    };
  }
  return { handled: false };
}
