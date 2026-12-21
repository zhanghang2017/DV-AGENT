import { createPageKey } from './page-key.js';
import { bounded, precheckError } from './control.js';
import { captureAXSnapshot } from './browser-cdp.js';
import { htmlToReadableMarkdown } from './web-tools.js';
import { snapshotEvalFrames, getCDPSnapshotFrames } from './browser-eval-context.js';
import type { BrowserRunContext, BrowserSnapshot, BrowserToolsHost } from './browser-tools.js';

export function handoffPageUrl(raw: string): string {
  try {
    const url = new URL(raw);
    if (url.protocol === 'http:' || url.protocol === 'https:') return url.origin + url.pathname;
  } catch {}
  return '';
}

export function getFrames(wc: any): Array<{ frameId: string; runner: any; url: string }> {
  const main = wc?.mainFrame;
  if (!main || typeof main.executeJavaScriptInIsolatedWorld !== 'function') {
    return [{ frameId: 'f0', runner: wc, url: wc.getURL?.() ?? '' }];
  }
  const raw: any[] = Array.isArray(main.framesInSubtree)
    ? main.framesInSubtree
    : [main, ...(Array.isArray(main.frames) ? main.frames : [])];
  const seen = new Set<any>();
  const out: Array<{ frameId: string; runner: any; url: string }> = [];
  for (const frame of raw) {
    if (!frame || seen.has(frame) || typeof frame.executeJavaScriptInIsolatedWorld !== 'function') continue;
    seen.add(frame);
    const frameId = frame === main ? 'f0' : `f${frame.frameTreeNodeId ?? out.length}`;
    out.push({ frameId, runner: frame, url: typeof frame.url === 'string' ? frame.url : '' });
  }
  return out.length ? out : [{ frameId: 'f0', runner: wc, url: wc.getURL?.() ?? '' }];
}

function boundedInt(value: unknown, fallback: number, min: number, max: number, label: string): number {
  if (value === undefined) return fallback;
  if (typeof value !== 'number' || !Number.isFinite(value) || !Number.isInteger(value) || value < min || value > max) {
    throw precheckError(`${label} 必须是 ${min}~${max} 之间的整数`);
  }
  return value;
}

export async function executeBrowserRead(
  host: BrowserToolsHost,
  args: any,
  t: { id: string; revision: number; title?: string },
  wc: any,
  revision: number,
  currentURL: string,
  protectedTab: boolean,
  signal: AbortSignal,
  _context: BrowserRunContext,
) {
  const readArgs = args && typeof args === 'object' && !Array.isArray(args) ? args : {};
  const mode = readArgs.mode === undefined ? 'snapshot' : readArgs.mode;
  if (mode !== 'snapshot' && mode !== 'article') throw precheckError('mode 仅支持 snapshot 或 article');
  const validViews = new Set(['text', 'elements', 'tables', 'links']);
  let views: string[] = ['text', 'elements'];
  if (readArgs.include !== undefined) {
    if (
      !Array.isArray(readArgs.include) ||
      !readArgs.include.length ||
      readArgs.include.some((v: unknown) => typeof v !== 'string' || !validViews.has(v))
    ) {
      throw precheckError('include 必须是非空数组，元素仅支持 text、elements、tables、links');
    }
    views = [...new Set(readArgs.include as string[])];
  }
  const wantText = views.includes('text');
  const wantElements = views.includes('elements');
  const wantTables = views.includes('tables');
  const wantLinks = views.includes('links');
  const selector = typeof readArgs.selector === 'string' && readArgs.selector.trim() ? readArgs.selector.trim() : undefined;
  const offset = boundedInt(readArgs.offset, 0, 0, 10000, 'offset');

  host.ensureConsoleWatcher(wc, t.id);
  await host.ensureDialogGuard(wc, t.id, revision, signal);
  let frames = getFrames(wc);
  if (wc.debugger && !wc.isDevToolsOpened?.() && !wc.debugger.isAttached?.()) {
    try {
      frames = await getCDPSnapshotFrames(wc, signal);
    } catch {
      signal.throwIfAborted();
      /* Keep the existing reader when CDP cannot attach. */
    }
  }
  let mainTitle = String(wc.getTitle?.() || t.title || '');
  let mainUrl = currentURL;

  if (mode === 'article') {
    const html = (await bounded(
      wc.executeJavaScriptInIsolatedWorld(999, [{ code: `document.documentElement?.outerHTML || ''` }]),
      signal,
    )) as string;
    const extracted = htmlToReadableMarkdown(String(html || ''), currentURL);
    const dialogs = await host.drainDialogs(wc, signal);
    const errors = host.consoleErrors.get(t.id) ?? [];
    if (errors.length) host.consoleErrors.delete(t.id);
    return {
      url: protectedTab ? handoffPageUrl(mainUrl) : mainUrl,
      ...(protectedTab ? { pageKey: createPageKey(mainUrl) } : { pageKey: createPageKey(mainUrl) }),
      pageRevision: revision,
      revision,
      title: extracted.title || mainTitle,
      mode: 'article',
      text: extracted.text.slice(0, 24000),
      ...(!protectedTab && dialogs.length ? { dialogs } : {}),
      ...(!protectedTab && errors.length ? { consoleErrors: errors } : {}),
    };
  }

  const allElements: any[] = [];
  const textParts: string[] = [];
  const documents = wantText || wantElements ? await snapshotEvalFrames(frames, signal) : undefined;
  if (wantText || wantElements) {
    const prefix = revision + '-' + Date.now() + '-' + Math.random().toString(36).slice(2, 7);
    const frameMap = new Map<string, any>();
    const boxes: BrowserSnapshot['boxes'] = [];
    const backendNodeIds = new Map<string, number>();
    if (wantText && !wantElements) host.snapshots.set(t.id, { revision, prefix, frames: frameMap, boxes, documents });
    let axSucceeded = false;
    const canUseCDP = !selector && Boolean(wc.debugger) && !wc.isDevToolsOpened?.() && !wc.debugger.isAttached?.();
    if (canUseCDP) {
      try {
        const captures = [];
        for (const frame of frames) {
          const ax = await captureAXSnapshot(wc, signal, {
            prefix: frame.frameId === 'f0' ? prefix : `${prefix}-${frame.frameId}`,
            maxElements: wantElements ? Math.max(0, 200 - captures.reduce((n, c) => n + c.ax.elements.length, 0)) : 0,
            maxChars: wantText ? 24000 : 8000,
            protectedTab,
            identity: documents?.get(frame.frameId),
          });
          captures.push({ frame, ax });
        }
        for (const { frame, ax } of captures) {
          if (ax.text || ax.elements.length) {
            axSucceeded = true;
            if (wantText && ax.text) {
              textParts.push(frame.frameId === 'f0' ? ax.text : `[iframe:${frame.frameId}]\n${ax.text}`);
            }
            if (wantElements) {
              for (const el of ax.elements) {
                allElements.push({
                  ref: el.ref,
                  frameId: frame.frameId,
                  role: el.role,
                  name: el.name,
                  ...(el.value ? { value: el.value } : {}),
                });
                frameMap.set(el.ref, frame.runner);
              }
              for (const [k, v] of ax.backendNodeIds) backendNodeIds.set(k, v);
              if (frame.frameId === 'f0') {
                ax.boxes.forEach((b, idx) => boxes.push({ index: idx + 1, ref: b.ref, rect: { x: b.x, y: b.y, w: b.width, h: b.height } }));
              }
            }
          }
        }
        if (wantElements && axSucceeded) host.snapshots.set(t.id, { revision, prefix, frames: frameMap, backendNodeIds, boxes, documents });
      } catch {
        /* Fall back to isolated-world DOM reader if CDP AXTree is unavailable. */
      }
    }
    if (!axSucceeded) {
      if (wantElements) host.snapshots.set(t.id, { revision, prefix, frames: frameMap, boxes, documents });
      let remainingElements = wantElements ? 200 : 0;
      let remainingText = wantText ? 20000 : 0;
      for (const frame of frames) {
        if (remainingElements <= 0 && remainingText <= 0) break;
        const framePrefix = `${prefix}-${frame.frameId}`;
        let frameResult: any;
        try {
          frameResult = await bounded(
            frame.runner.executeJavaScriptInIsolatedWorld(999, [
              {
                code: `(() => {
              const SELECTOR = 'a,button,input,textarea,select,[role="button"],[role="link"],[role="checkbox"],[role="radio"],[role="tab"],[role="menuitem"],[role="option"],[contenteditable]:not([contenteditable="false"])';
              const scopeSelector = ${JSON.stringify(selector ?? '')};
              const seen = new Set();
              const collected = [];
              const pushEl = (el, allowHiddenFile = false) => {
                if (!el || seen.has(el) || collected.length >= ${remainingElements}) return;
                const isFileInput = el.tagName === 'INPUT' && (el.getAttribute('type') || '').toLowerCase() === 'file';
                const visible = Boolean(el.getClientRects().length) && getComputedStyle(el).visibility !== 'hidden';
                if (visible || (allowHiddenFile && isFileInput)) {
                  seen.add(el);
                  collected.push(el);
                }
              };
              const visit = (root, allowHiddenFile = false) => {
                if (!root || collected.length >= ${remainingElements}) return;
                if (root !== document && typeof root.matches === 'function' && root.matches(SELECTOR)) {
                  pushEl(root, allowHiddenFile);
                }
                for (const el of root.querySelectorAll(SELECTOR)) {
                  if (collected.length >= ${remainingElements}) break;
                  pushEl(el, allowHiddenFile);
                }
                for (const node of root.querySelectorAll('*')) {
                  if (collected.length >= ${remainingElements}) break;
                  if (node.shadowRoot) visit(node.shadowRoot, allowHiddenFile);
                }
              };
              let scopeRoots = null;
              if (scopeSelector) {
                try {
                  scopeRoots = [...document.querySelectorAll(scopeSelector)];
                } catch (err) {
                  return { url: location.href, title: document.title, text: '', elements: [], selectorError: String(err?.message || err) };
                }
              }
              if (${remainingElements} > 0) {
                if (scopeRoots) {
                  for (const root of scopeRoots) {
                    if (collected.length >= ${remainingElements}) break;
                    visit(root, true);
                  }
                } else {
                  visit(document, false);
                }
              }
              globalThis.__agentElements = new Map();
              const refs = collected.map((e, i) => {
                const ref = ${JSON.stringify(framePrefix)} + '-' + (i + 1);
                globalThis.__agentElements.set(ref, e);
                const r = e.getBoundingClientRect();
                const item = {
                  ref,
                  ...( ${JSON.stringify(frame.frameId)} !== 'f0' ? { frameId: ${JSON.stringify(frame.frameId)} } : {} ),
                  tag: e.tagName.toLowerCase(),
                  type: e.getAttribute('type'),
                  label: (e.getAttribute('aria-label') || e.getAttribute('placeholder') || e.innerText || e.getAttribute('title') || e.getAttribute('name') || '').trim().slice(0, 180),
                  value: ((${protectedTab} && e.matches('input,textarea,select,[contenteditable]')) || e.type === 'password' || e.form?.querySelector('input[type=password]') && e.matches('input,textarea,select') || /one-time-code|cc-/.test((e.getAttribute('autocomplete') || '').toLowerCase()) || /password|passwd|otp|pin|cvv|secret|token/i.test((e.getAttribute('name') || e.getAttribute('aria-label') || ''))) ? '[redacted]' : String(e.value ?? '').slice(0, 200),
                  rect: { x: Math.round(r.left), y: Math.round(r.top), w: Math.round(r.width), h: Math.round(r.height) },
                  inViewport: r.bottom > 0 && r.right > 0 && r.top < window.innerHeight && r.left < window.innerWidth
                };
                if (e.disabled || e.getAttribute('aria-disabled') === 'true') item.disabled = true;
                if (typeof e.checked === 'boolean') item.checked = e.checked;
                else if (e.getAttribute('aria-checked') === 'true' || e.getAttribute('aria-checked') === 'false') item.checked = e.getAttribute('aria-checked') === 'true';
                const expanded = e.getAttribute('aria-expanded');
                if (expanded === 'true' || expanded === 'false') item.expanded = expanded === 'true';
                if (e instanceof HTMLSelectElement) {
                  item.options = [...e.options].slice(0, 50).map(o => ({ value: o.value, text: o.text.slice(0, 80), selected: o.selected }));
                }
                return item;
              });
              const rawText = ${remainingText} > 0
                ? (scopeRoots
                    ? scopeRoots.map(r => (r.innerText || r.textContent || '').trim()).filter(Boolean).join('\\n')
                    : (document.body?.innerText || ''))
                : '';
              return { url: location.href, title: document.title, text: rawText.slice(0, ${remainingText}), elements: refs };
            })()`,
              },
            ]),
            signal,
          );
        } catch {
          continue;
        }
        if (!frameResult || typeof frameResult !== 'object') continue;
        if (typeof frameResult.selectorError === 'string' && frameResult.selectorError) {
          throw precheckError(`无效 CSS 选择器: ${frameResult.selectorError}`);
        }
        if (frame.frameId === 'f0') {
          mainTitle = String(frameResult.title || '');
          mainUrl = String(frameResult.url || currentURL);
        }
        if (wantElements) {
          const frameEls = Array.isArray(frameResult.elements) ? frameResult.elements : [];
          for (let i = 0; i < frameEls.length; i++) {
            const el = frameEls[i];
            if (el && typeof el.ref === 'string') {
              frameMap.set(el.ref, frame.runner);
              if (frame.frameId === 'f0' && el.rect && el.inViewport !== false) {
                boxes.push({ index: allElements.length + i + 1, ref: el.ref, rect: el.rect });
              }
            }
          }
          allElements.push(...frameEls);
          remainingElements = Math.max(0, remainingElements - frameEls.length);
        }
        if (wantText) {
          const frameText = typeof frameResult.text === 'string' ? frameResult.text.trim() : '';
          if (frameText && remainingText > 0) {
            const chunk =
              frame.frameId === 'f0'
                ? frameText
                : `[iframe:${frame.frameId} ${protectedTab ? handoffPageUrl(frame.url) : frame.url}]\n${frameText}`;
            textParts.push(chunk.slice(0, remainingText));
            remainingText = Math.max(0, remainingText - chunk.length);
          }
        }
      }
    }
  }

  let tablesPayload: Record<string, any> | undefined;
  if (wantTables) {
    const maxTables = boundedInt(readArgs.limit, 10, 1, 30, 'limit');
    const maxRows = boundedInt(readArgs.maxRows, 50, 1, 200, 'maxRows');
    const collected: any[] = [];
    for (const frame of frames) {
      let frameResult: any;
      try {
        frameResult = await bounded(
          frame.runner.executeJavaScriptInIsolatedWorld(999, [
            {
              code: `(() => {
              const sel = ${JSON.stringify(selector ?? '')};
              const maxRows = ${maxRows};
              const redacted = ${Boolean(protectedTab)};
              let roots = [document];
              if (sel) {
                try {
                  document.querySelectorAll(sel);
                } catch {
                  return { invalidSelector: true };
                }
                const matched = [];
                const findRoots = (r) => {
                  if (!r) return;
                  for (const el of r.querySelectorAll(sel)) matched.push(el);
                  for (const node of r.querySelectorAll('*')) if (node.shadowRoot) findRoots(node.shadowRoot);
                };
                findRoots(document);
                roots = matched;
              }
              const tables = [];
              const seen = new Set();
              const addTable = (el) => {
                if (!el || seen.has(el)) return;
                if (!el.getClientRects().length || getComputedStyle(el).visibility === 'hidden') return;
                seen.add(el);
                tables.push(el);
              };
              const visitTables = (root) => {
                if (!root) return;
                if (root instanceof Element && root.matches('table,[role="table"],[role="grid"]')) addTable(root);
                for (const el of root.querySelectorAll('table,[role="table"],[role="grid"]')) addTable(el);
                for (const node of root.querySelectorAll('*')) if (node.shadowRoot) visitTables(node.shadowRoot);
              };
              for (const r of roots) visitTables(r);
              const cleanCell = (cell) => {
                if (!cell) return '';
                if (redacted && cell.querySelector('input[type="password"],input,textarea,select')) return '[redacted]';
                return String(cell.innerText || cell.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 300);
              };
              const extracted = tables.map((tbl) => {
                const isNative = tbl.tagName.toLowerCase() === 'table';
                let caption = '';
                let headers = [];
                let allRows = [];
                if (isNative) {
                  caption = String(tbl.caption?.innerText || tbl.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 180);
                  const headRows = tbl.tHead ? [...tbl.tHead.rows] : [];
                  if (headRows.length) {
                    headers = [...headRows[headRows.length - 1].cells].map(cleanCell);
                    for (const tb of [...tbl.tBodies]) {
                      for (const tr of [...tb.rows]) allRows.push([...tr.cells].map(cleanCell));
                    }
                  } else {
                    const trs = [...tbl.rows];
                    if (trs.length && [...trs[0].cells].every(c => c.tagName.toLowerCase() === 'th')) {
                      headers = [...trs[0].cells].map(cleanCell);
                      for (const tr of trs.slice(1)) allRows.push([...tr.cells].map(cleanCell));
                    } else {
                      for (const tr of trs) allRows.push([...tr.cells].map(cleanCell));
                    }
                  }
                } else {
                  caption = String(tbl.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 180);
                  const rowEls = [...tbl.querySelectorAll('[role="row"]')];
                  for (const r of rowEls) {
                    const colHeaders = [...r.querySelectorAll('[role="columnheader"]')];
                    if (colHeaders.length && !headers.length) {
                      headers = colHeaders.map(cleanCell);
                      continue;
                    }
                    const cells = [...r.querySelectorAll('[role="cell"],[role="gridcell"]')];
                    if (cells.length) allRows.push(cells.map(cleanCell));
                  }
                }
                const totalRows = allRows.length;
                const rows = allRows.slice(0, maxRows);
                return {
                  ...(caption ? { caption } : {}),
                  headers,
                  rows,
                  totalRows,
                  truncated: totalRows > rows.length,
                };
              }).filter(t => t.headers.length > 0 || t.rows.length > 0);
              return { url: location.href, title: document.title, tables: extracted };
            })()`,
              },
            ]),
          signal,
        );
      } catch {
        continue;
      }
      if (!frameResult || typeof frameResult !== 'object') continue;
      if (frameResult.invalidSelector) throw precheckError(`无效 CSS 选择器 "${selector}"，请检查语法或省略 selector 参数`);
      if (frame.frameId === 'f0' && !mainTitle) {
        mainTitle = String(frameResult.title || '');
        mainUrl = String(frameResult.url || currentURL);
      }
      const frameTables = Array.isArray(frameResult.tables) ? frameResult.tables : [];
      for (const item of frameTables) {
        collected.push({ index: collected.length, ...(frame.frameId !== 'f0' ? { frameId: frame.frameId } : {}), ...item });
      }
    }
    const totalMatched = collected.length;
    const pageTables = collected.slice(offset, offset + maxTables);
    const hasMore = offset + pageTables.length < totalMatched;
    const meta = {
      totalMatched,
      returnedCount: pageTables.length,
      offset,
      hasMore,
      truncated: hasMore || pageTables.some((item) => Boolean(item.truncated)),
    };
    tablesPayload = { tables: pageTables, tablesMeta: meta, ...(views.length === 1 ? meta : {}) };
  }

  let linksPayload: Record<string, any> | undefined;
  if (wantLinks) {
    const query = typeof readArgs.query === 'string' && readArgs.query.trim() ? readArgs.query.trim().toLowerCase() : undefined;
    const sameOriginOnly = Boolean(readArgs.sameOriginOnly);
    const maxLinks = boundedInt(readArgs.limit, 100, 1, 300, 'limit');
    let mainOrigin = '';
    try {
      mainOrigin = new URL(currentURL).origin;
    } catch {}
    const dedup = new Map<string, any>();
    for (const frame of frames) {
      let frameResult: any;
      try {
        frameResult = await bounded(
          frame.runner.executeJavaScriptInIsolatedWorld(999, [
            {
              code: `(() => {
              const sel = ${JSON.stringify(selector ?? '')};
              let roots = [document];
              if (sel) {
                try {
                  document.querySelectorAll(sel);
                } catch {
                  return { invalidSelector: true };
                }
                const matched = [];
                const findRoots = (r) => {
                  if (!r) return;
                  for (const el of r.querySelectorAll(sel)) matched.push(el);
                  for (const node of r.querySelectorAll('*')) if (node.shadowRoot) findRoots(node.shadowRoot);
                };
                findRoots(document);
                roots = matched;
              }
              const items = [];
              const visitLinks = (root) => {
                if (!root) return;
                if (root instanceof Element && root.matches('a[href],[role="link"][href],[role="link"][data-href]')) items.push(root);
                for (const el of root.querySelectorAll('a[href],[role="link"][href],[role="link"][data-href]')) items.push(el);
                for (const node of root.querySelectorAll('*')) if (node.shadowRoot) visitLinks(node.shadowRoot);
              };
              for (const r of roots) visitLinks(r);
              const links = [];
              for (const el of items) {
                const rawHref = (el.getAttribute('href') || el.getAttribute('data-href') || '').trim();
                if (!rawHref || /^(?:javascript|data|mailto|tel):/i.test(rawHref)) continue;
                let resolved;
                try { resolved = new URL(rawHref, location.href); } catch { continue; }
                if (resolved.protocol !== 'http:' && resolved.protocol !== 'https:') continue;
                const href = resolved.href.endsWith('#') ? resolved.href.slice(0, -1) : resolved.href;
                const text = String(el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '').replace(/\\s+/g, ' ').trim().slice(0, 180);
                links.push({ text, href, origin: resolved.origin });
              }
              return { url: location.href, title: document.title, links };
            })()`,
              },
            ]),
          signal,
        );
      } catch {
        continue;
      }
      if (!frameResult || typeof frameResult !== 'object') continue;
      if (frameResult.invalidSelector) throw precheckError(`无效 CSS 选择器 "${selector}"，请检查语法或省略 selector 参数`);
      if (frame.frameId === 'f0') {
        if (!mainTitle) mainTitle = String(frameResult.title || '');
        mainUrl = String(frameResult.url || currentURL);
        try {
          mainOrigin = new URL(mainUrl).origin;
        } catch {}
      }
      const frameLinks = Array.isArray(frameResult.links) ? frameResult.links : [];
      for (const item of frameLinks) {
        if (!item || typeof item.href !== 'string') continue;
        const isExternal = Boolean(mainOrigin && item.origin && item.origin !== mainOrigin);
        if (sameOriginOnly && isExternal) continue;
        if (query && !String(item.text || '').toLowerCase().includes(query) && !item.href.toLowerCase().includes(query)) continue;
        const existing = dedup.get(item.href);
        if (!existing || (item.text && item.text.length > String(existing.text || '').length)) {
          dedup.set(item.href, {
            text: String(item.text || ''),
            href: item.href,
            origin: String(item.origin || ''),
            isExternal,
            ...(frame.frameId !== 'f0' ? { frameId: frame.frameId } : {}),
          });
        }
      }
    }
    const allLinks = [...dedup.values()];
    const totalMatched = allLinks.length;
    const pageLinks = allLinks.slice(offset, offset + maxLinks);
    const hasMore = offset + pageLinks.length < totalMatched;
    const meta = { totalMatched, returnedCount: pageLinks.length, offset, hasMore, truncated: hasMore };
    linksPayload = { links: pageLinks, linksMeta: meta, ...(views.length === 1 ? meta : {}) };
  }

  const dialogs = await host.drainDialogs(wc, signal);
  const errors = host.consoleErrors.get(t.id) ?? [];
  if (errors.length) host.consoleErrors.delete(t.id);
  return {
    url: protectedTab ? handoffPageUrl(mainUrl) : mainUrl,
    pageKey: createPageKey(mainUrl),
    pageRevision: revision,
    revision,
    title: mainTitle,
    ...(wantText ? { text: textParts.join('\n\n') } : {}),
    ...(wantElements ? { elements: allElements } : {}),
    ...(documents
      ? {
          frames: [...documents.values()].map((frame) => ({
            frameId: frame.frameId,
            url: protectedTab ? handoffPageUrl(frame.url) : frame.url,
          })),
        }
      : {}),
    ...(tablesPayload ?? {}),
    ...(linksPayload ?? {}),
    ...(!protectedTab && dialogs.length ? { dialogs } : {}),
    ...(!protectedTab && errors.length ? { consoleErrors: errors } : {}),
  };
}
