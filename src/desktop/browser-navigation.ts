import { bounded } from './control.js';
import { searchURL } from './search-url.js';
import { fetchWeb, filterSearchResults, htmlToReadableMarkdown, searchWeb, unwrapSearchRedirect } from './web-tools.js';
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
    if ('results' in res && !res.results.length && typeof args?.query === 'string' && host.tabs && typeof host.tabs.create === 'function') {
      try {
        const workId = host.ensureWorkTab(context);
        const workTab = host.tabs.get(workId);
        const nav = await host.navigateWithMetadata(workId, res.searchUrl, signal);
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
          if (filtered.length) return { handled: true, result: { query: res.query, engine: res.engine + ':browser', searchUrl: nav.url, results: filtered } };
        }
      } catch {
        /* Return original HTTP search result if background browser fallback fails. */
      }
    }
    return { handled: true, result: res };
  }
  if (name === 'web_fetch') {
    const res: any = await fetchWeb(args, authorize, signal);
    if (res && !('items' in res) && res.needsBrowserRender && res.url && host.tabs && typeof host.tabs.create === 'function') {
      try {
        const workId = host.ensureWorkTab(context);
        const workTab = host.tabs.get(workId);
        const nav = await host.navigateWithMetadata(workId, res.url, signal);
        const html = (await bounded(
          workTab.view.webContents.executeJavaScriptInIsolatedWorld(999, [{ code: 'document.documentElement?document.documentElement.outerHTML:""' }]),
          signal,
        )) as string;
        if (typeof html === 'string' && html.length > 0) {
          const rendered = htmlToReadableMarkdown(html, nav.url || res.url);
          if (rendered.text.length > (res.text?.length ?? 0)) {
            const maxChars =
              typeof args?.maxChars === 'number' && Number.isFinite(args.maxChars)
                ? Math.max(500, Math.min(50_000, Math.floor(args.maxChars)))
                : 16_000;
            const truncated = rendered.text.length > maxChars;
            return {
              handled: true,
              result: {
                url: nav.url || res.url,
                status: res.status,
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
      throw new Error('目标标签页未授权访问；如需读取用户已打开的其他标签页，请由用户通过 @ 显式共享');
    }
    host.tabs.get(args.tabId);
    context.claimTab?.(args.tabId);
    if (args.tabId !== target.tabId && host.transfersSize()) await host.clearImages();
    target.tabId = args.tabId;
    host.tabs.select(args.tabId);
    return { handled: true, result: { tabId: args.tabId } };
  }
  if (name === 'browser_open' || name === 'browser_search') {
    if (host.transfersSize()) await host.clearImages();
    let href: string;
    let detail: string;
    if (name === 'browser_search') {
      if (typeof args.query !== 'string' || !args.query.trim()) throw new Error('请输入搜索词');
      const query = args.query.trim();
      href = searchURL(query);
      detail = `Bing 搜索 · ${query}\n${href}`;
    } else {
      const { address } = await import('./tabs.js');
      href = address(String(args.url));
      detail = href;
    }
    const origin = new URL(href).origin;
    await authorize('web:' + origin, detail);
    signal.throwIfAborted();
    let id: string;
    const shouldActivate = name === 'browser_open' && args.activate === true;
    if (name === 'browser_search') {
      id = host.ensureWorkTab(context);
      await host.clearImages(id);
    } else if (shouldActivate) {
      let reuseBlankId: string | undefined;
      if (host.hasTab(target.tabId)) {
        const currentTab = host.tabs.get(target.tabId);
        const curUrl = currentTab.view.webContents.getURL() || currentTab.url || '';
        if (!curUrl || curUrl === 'dv://newtab') reuseBlankId = currentTab.id;
      }
      if (reuseBlankId) {
        id = reuseBlankId;
        host.tabs.select(id);
      } else {
        id = host.tabs.create('', { activate: true });
      }
      context.markAgentTab?.(id);
      context.claimTab?.(id);
    } else {
      id = host.tabs.create('', { activate: false, hidden: true });
      context.markAgentTab?.(id);
      if (!host.hasTab(context.workTabId)) context.setWorkTab?.(id);
      context.claimTab?.(id);
    }
    const navigation = await host.navigateWithMetadata(id, href, signal);
    const finalURL = host.tabs.get(id).view.webContents.getURL();
    if (/^https?:/.test(finalURL) && new URL(finalURL).origin !== origin) await authorize('web:' + new URL(finalURL).origin, finalURL);
    signal.throwIfAborted();
    if (name === 'browser_search' && !/^https?:/.test(finalURL)) throw new Error('搜索结果页未加载');
    target.tabId = id;
    if (name === 'browser_search') return { handled: true, result: { tabId: id, url: finalURL } };
    return { handled: true, result: { ...(await host.navigationResult(navigation, signal, context)), active: shouldActivate } };
  }
  if (name === 'browser_navigate') {
    const t = host.tabs.get(target.tabId);
    const wc = t.view.webContents;
    const { address } = await import('./tabs.js');
    const href = address(String(args.url));
    const origin = new URL(href).origin;
    const currentUrl = wc.getURL();
    const isAgentOwned = context.isAgentTab ? context.isAgentTab(t.id) : true;
    const isProtectedUserTab = !isAgentOwned && /^(?:https?|artifact):/.test(currentUrl) && new URL(currentUrl).origin !== origin;
    await authorize('web:' + origin, href);
    signal.throwIfAborted();
    if (isProtectedUserTab) {
      const workId = host.ensureWorkTab(context);
      await host.clearImages(workId);
      const navigation = await host.navigateWithMetadata(workId, href, signal);
      const finalURL = navigation.url;
      if (/^https?:/.test(finalURL) && new URL(finalURL).origin !== origin) await authorize('web:' + new URL(finalURL).origin, finalURL);
      signal.throwIfAborted();
      target.tabId = workId;
      return { handled: true, result: { ...(await host.navigationResult(navigation, signal, context)), routedToWorkTab: true } };
    }
    await host.clearImages(t.id);
    const navigation = await host.navigateWithMetadata(t.id, href, signal);
    const finalURL = navigation.url;
    if (/^https?:/.test(finalURL) && new URL(finalURL).origin !== origin) await authorize('web:' + new URL(finalURL).origin, finalURL);
    signal.throwIfAborted();
    return { handled: true, result: await host.navigationResult(navigation, signal, context) };
  }
  return { handled: false };
}
