import type { Page } from 'playwright';

export interface BrowserInspectTargetInput {
  id?: string;
  selector?: string;
  text?: string;
  ref?: string;
}

export type BrowserInspectIncludeDimension =
  | 'dom'
  | 'box'
  | 'geometry'
  | 'styles'
  | 'computedStyles'
  | 'rules'
  | 'matchedRules'
  | 'styleSources'
  | 'ancestors'
  | 'parentLayout'
  | 'viewport';

export interface BrowserInspectArgs {
  selector?: string;
  targets?: Array<string | BrowserInspectTargetInput>;
  include?: BrowserInspectIncludeDimension[];
  styleProperties?: string[];
  maxAncestors?: number;
  tabId?: string;
}

export interface BrowserInspectEvidenceItem {
  target: string;
  attribute: string;
  value: unknown;
  source: string;
  pageVersion: number;
  confidence: 'high' | 'medium' | 'low';
  evidenceRole: 'environment' | 'location' | 'symptom' | 'cause' | 'verification';
  elementInstance?: string;
}

export interface BrowserInspectElementResult {
  targetId: string;
  selector: string;
  matched: boolean;
  matchCount: number;
  elementInstance?: string;
  dom?: Record<string, unknown>;
  box?: Record<string, unknown>;
  parentLayout?: Record<string, unknown>;
  computedStyles?: Record<string, string>;
  matchedRules?: Array<{
    selector: string;
    origin: string;
    source: string;
    properties: Record<string, string>;
    media?: string;
  }>;
  ancestors?: Array<Record<string, unknown>>;
  unavailableFields?: string[];
  limitations: string[];
}

export interface BrowserInspectResult {
  tool: 'browser_inspect';
  readOnly: true;
  page: {
    url: string;
    title: string;
    tabId: string;
    pageRevision: number;
    viewport?: {
      width: number;
      height: number;
      scrollX: number;
      scrollY: number;
      devicePixelRatio: number;
    };
  };
  elements: BrowserInspectElementResult[];
  evidence: BrowserInspectEvidenceItem[];
  limitations: string[];
}

export const DEFAULT_INSPECT_STYLE_PROPERTIES = [
  'display',
  'visibility',
  'opacity',
  'position',
  'z-index',
  'overflow',
  'overflow-x',
  'overflow-y',
  'width',
  'height',
  'min-width',
  'max-width',
  'min-height',
  'max-height',
  'margin',
  'margin-left',
  'margin-right',
  'padding',
  'box-sizing',
  'flex-direction',
  'justify-content',
  'align-items',
  'align-self',
  'justify-self',
  'text-align',
  'grid-template-columns',
  'color',
  'background-color',
  'font-size',
  'font-weight',
  'line-height',
  'pointer-events',
  'transform',
];

const MAX_TARGETS = 12;
const MAX_ANCESTORS_LIMIT = 10;

function normalizeTargets(args: BrowserInspectArgs): Array<{ id: string; selector?: string; text?: string; ref?: string }> {
  const out: Array<{ id: string; selector?: string; text?: string; ref?: string }> = [];
  if (Array.isArray(args.targets) && args.targets.length > 0) {
    for (let i = 0; i < Math.min(args.targets.length, MAX_TARGETS); i++) {
      const item = args.targets[i];
      if (typeof item === 'string' && item.trim()) {
        const sel = item.trim();
        out.push({ id: sel, selector: sel });
        continue;
      }
      if (!item || typeof item !== 'object') continue;
      const selector = typeof item.selector === 'string' && item.selector.trim() ? item.selector.trim() : undefined;
      const text = typeof item.text === 'string' && item.text.trim() ? item.text.trim() : undefined;
      const ref = typeof item.ref === 'string' && item.ref.trim() ? item.ref.trim() : undefined;
      if (!selector && !text && !ref) continue;
      const id =
        (typeof item.id === 'string' && item.id.trim()) ||
        selector ||
        ref ||
        (text ? `text:${text.slice(0, 32)}` : `target_${i + 1}`);
      out.push({ id, selector, text, ref });
    }
  } else if (typeof args.selector === 'string' && args.selector.trim()) {
    const sel = args.selector.trim();
    out.push({ id: sel, selector: sel });
  }
  return out;
}

function normalizeIncludeSet(rawInclude?: BrowserInspectIncludeDimension[]): Set<string> {
  if (!Array.isArray(rawInclude) || rawInclude.length === 0) {
    return new Set(['dom', 'box', 'styles', 'rules', 'ancestors', 'parentLayout', 'viewport']);
  }
  const out = new Set<string>();
  for (const dim of rawInclude) {
    if (dim === 'geometry' || dim === 'box') out.add('box');
    else if (dim === 'computedStyles' || dim === 'styles') out.add('styles');
    else if (dim === 'matchedRules' || dim === 'styleSources' || dim === 'rules') out.add('rules');
    else if (dim === 'parentLayout') {
      out.add('parentLayout');
      out.add('ancestors');
    } else if (dim === 'ancestors') {
      out.add('ancestors');
      out.add('parentLayout');
    } else if (dim === 'dom' || dim === 'viewport') {
      out.add(dim);
    }
  }
  return out;
}

/**
 * Strictly read-only structured browser inspection reusing Playwright + CDP.
 * Never mutates DOM, styles, focus, or scroll position.
 * Explicitly reports capability boundaries (hidden elements, cross-origin stylesheets,
 * unconfirmed style sources, shadow DOM, missing targets).
 */
export async function inspectPageTargets(
  page: Page,
  rawArgs: Record<string, unknown>,
  meta: { tabId: string; pageRevision: number },
): Promise<BrowserInspectResult> {
  const args = (rawArgs && typeof rawArgs === 'object' ? rawArgs : {}) as BrowserInspectArgs;
  const targets = normalizeTargets(args);
  const includeSet = normalizeIncludeSet(args.include);
  const styleProps =
    Array.isArray(args.styleProperties) && args.styleProperties.length > 0
      ? args.styleProperties.filter((p): p is string => typeof p === 'string' && p.trim().length > 0).slice(0, 40)
      : DEFAULT_INSPECT_STYLE_PROPERTIES;
  const maxAncestors = Math.max(
    0,
    Math.min(MAX_ANCESTORS_LIMIT, typeof args.maxAncestors === 'number' ? Math.floor(args.maxAncestors) : 5),
  );

  // 1. Pure read-only DOM, bounding box, computed styles, ancestor layout, and viewport snapshot.
  const domSnapshot = await page.evaluate(
    ({
      targets: reqTargets,
      includeDom,
      includeBox,
      includeStyles,
      includeAncestors,
      includeViewport,
      styleProps: props,
      maxAncestors: maxAnc,
    }) => {
      const vw = window.innerWidth || document.documentElement?.clientWidth || 0;
      const vh = window.innerHeight || document.documentElement?.clientHeight || 0;
      const pageInfo = {
        url: location.href,
        title: document.title || '',
        ...(includeViewport
          ? {
              viewport: {
                width: vw,
                height: vh,
                scrollX: window.scrollX || 0,
                scrollY: window.scrollY || 0,
                devicePixelRatio: window.devicePixelRatio || 1,
              },
            }
          : {}),
      };

      const crossOriginStylesheets: string[] = [];
      for (const sheet of Array.from(document.styleSheets || [])) {
        try {
          void sheet.cssRules;
        } catch {
          crossOriginStylesheets.push(sheet.href || 'inline-cross-origin');
        }
      }

      const findByTarget = (t: { id: string; selector?: string; text?: string; ref?: string }) => {
        let matched: Element[] = [];
        let selectorUsed = t.selector || '';
        const limits: string[] = [];
        if (t.selector) {
          try {
            matched = Array.from(document.querySelectorAll(t.selector));
          } catch {
            limits.push(`invalid_selector:${t.selector}`);
          }
        } else if (t.ref) {
          const byAttr = document.querySelectorAll(`[data-ref="${CSS.escape(t.ref)}"], [aria-label="${CSS.escape(t.ref)}"]`);
          matched = Array.from(byAttr);
          selectorUsed = t.ref;
        } else if (t.text) {
          const needle = t.text.toLowerCase();
          const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_ELEMENT);
          let node = walker.nextNode() as Element | null;
          while (node && matched.length < 5) {
            const txt = (node.textContent || '').trim();
            if (txt && txt.toLowerCase().includes(needle) && node.children.length === 0) {
              matched.push(node);
            }
            node = walker.nextNode() as Element | null;
          }
          selectorUsed = `text:${t.text}`;
        }
        return { matched, selectorUsed, limits };
      };

      const buildCssPath = (el: Element): string => {
        if (el.id) return `#${CSS.escape(el.id)}`;
        const parts: string[] = [];
        let cur: Element | null = el;
        let depth = 0;
        while (cur && cur.nodeType === 1 && depth < 5) {
          let part = cur.tagName.toLowerCase();
          if (cur.id) {
            parts.unshift(`#${CSS.escape(cur.id)}`);
            break;
          }
          const cls = Array.from(cur.classList || []).slice(0, 2);
          if (cls.length) part += '.' + cls.map((c) => CSS.escape(c)).join('.');
          parts.unshift(part);
          cur = cur.parentElement;
          depth++;
        }
        return parts.join(' > ');
      };

      const elements = reqTargets.map((t) => {
        const { matched, selectorUsed, limits } = findByTarget(t);
        if (matched.length === 0) {
          limits.push('element_not_found');
          return {
            targetId: t.id,
            selector: selectorUsed || t.id,
            matched: false,
            matchCount: 0,
            cssPath: '',
            limitations: limits,
          };
        }
        const el = matched[0];
        const cs = window.getComputedStyle(el);
        const rect = el.getBoundingClientRect();
        let hiddenReason = '';
        if (cs.display === 'none') hiddenReason = 'display:none';
        else if (cs.visibility === 'hidden' || cs.visibility === 'collapse') hiddenReason = `visibility:${cs.visibility}`;
        else if (parseFloat(cs.opacity || '1') === 0) hiddenReason = 'opacity:0';
        else if (rect.width === 0 && rect.height === 0) hiddenReason = 'zero_size';

        const visible = !hiddenReason;
        if (!visible) {
          limits.push(`hidden_element:${hiddenReason}`);
        }
        if (el.getRootNode() instanceof ShadowRoot) {
          limits.push('shadow_dom_boundary');
        }

        const siblingIndex = el.parentElement
          ? Array.from(el.parentElement.children).indexOf(el)
          : 0;
        const cssPathVal = buildCssPath(el);
        const elementInstance = `${el.tagName.toLowerCase()}${el.id ? `#${el.id}` : ''}@${cssPathVal}#${siblingIndex}`;

        const out: Record<string, unknown> = {
          targetId: t.id,
          selector: selectorUsed || cssPathVal,
          matched: true,
          matchCount: matched.length,
          cssPath: cssPathVal,
          elementInstance,
          limitations: limits,
        };

        if (includeDom) {
          const attrs: Record<string, string> = {};
          for (const attr of Array.from(el.attributes || []).slice(0, 16)) {
            if (/token|secret|password|auth/i.test(attr.name)) continue;
            attrs[attr.name] = String(attr.value || '').slice(0, 120);
          }
          out.dom = {
            tagName: el.tagName.toLowerCase(),
            id: el.id || '',
            classList: Array.from(el.classList || []).slice(0, 12),
            role: el.getAttribute('role') || '',
            textPreview: (el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 160),
            attributes: attrs,
            childCount: el.children.length,
            visible,
            ...(hiddenReason ? { hiddenReason } : {}),
          };
        }

        if (includeBox) {
          const inViewport =
            rect.width > 0 &&
            rect.height > 0 &&
            rect.bottom > 0 &&
            rect.right > 0 &&
            rect.top < vh &&
            rect.left < vw;
          out.box = {
            x: Math.round(rect.x * 100) / 100,
            y: Math.round(rect.y * 100) / 100,
            width: Math.round(rect.width * 100) / 100,
            height: Math.round(rect.height * 100) / 100,
            top: Math.round(rect.top * 100) / 100,
            left: Math.round(rect.left * 100) / 100,
            right: Math.round(rect.right * 100) / 100,
            bottom: Math.round(rect.bottom * 100) / 100,
            inViewport,
          };
        }

        if (includeStyles) {
          const computedStyles: Record<string, string> = {};
          for (const prop of props) {
            const val = cs.getPropertyValue(prop);
            if (val !== '') computedStyles[prop] = val;
          }
          out.computedStyles = computedStyles;
        }

        if (includeAncestors && maxAnc > 0) {
          const ancestors: Array<Record<string, unknown>> = [];
          let cur = el.parentElement;
          let depth = 0;
          while (cur && depth < maxAnc) {
            const acs = window.getComputedStyle(cur);
            const ar = cur.getBoundingClientRect();
            const ancItem = {
              tagName: cur.tagName.toLowerCase(),
              id: cur.id || '',
              classList: Array.from(cur.classList || []).slice(0, 6),
              display: acs.display,
              position: acs.position,
              justifyContent: acs.justifyContent,
              alignItems: acs.alignItems,
              textAlign: acs.textAlign,
              overflow: acs.overflow,
              visibility: acs.visibility,
              opacity: acs.opacity,
              zIndex: acs.zIndex,
              transform: acs.transform !== 'none' ? acs.transform : 'none',
              width: Math.round(ar.width * 100) / 100,
              height: Math.round(ar.height * 100) / 100,
              left: Math.round(ar.left * 100) / 100,
              right: Math.round(ar.right * 100) / 100,
            };
            ancestors.push(ancItem);
            if (depth === 0) {
              out.parentLayout = ancItem;
            }
            cur = cur.parentElement;
            depth++;
          }
          out.ancestors = ancestors;
        }

        return out;
      });

      return {
        pageInfo,
        elements,
        crossOriginStylesheets,
      };
    },
    {
      targets,
      includeDom: includeSet.has('dom'),
      includeBox: includeSet.has('box'),
      includeStyles: includeSet.has('styles'),
      includeAncestors: includeSet.has('ancestors'),
      includeViewport: includeSet.has('viewport'),
      styleProps,
      maxAncestors,
    },
  );

  const globalLimitations: string[] = [];
  if (domSnapshot.crossOriginStylesheets.length > 0) {
    globalLimitations.push(`cross_origin_stylesheet:${domSnapshot.crossOriginStylesheets.slice(0, 4).join(',')}`);
  }

  // 2. Optional CDP CSS matched rules & stylesheet source inspection (pure read-only).
  const elements: BrowserInspectElementResult[] = domSnapshot.elements.map((rawEl: any) => ({
    targetId: String(rawEl.targetId || ''),
    selector: String(rawEl.selector || ''),
    matched: Boolean(rawEl.matched),
    matchCount: Number(rawEl.matchCount || 0),
    ...(rawEl.elementInstance ? { elementInstance: `${String(rawEl.elementInstance)}@rev${meta.pageRevision}` } : {}),
    ...(rawEl.dom ? { dom: rawEl.dom } : {}),
    ...(rawEl.box ? { box: rawEl.box } : {}),
    ...(rawEl.parentLayout ? { parentLayout: rawEl.parentLayout } : {}),
    ...(rawEl.computedStyles ? { computedStyles: rawEl.computedStyles } : {}),
    ...(rawEl.ancestors ? { ancestors: rawEl.ancestors } : {}),
    ...(!rawEl.matched ? { unavailableFields: ['dom', 'box', 'parentLayout', 'computedStyles', 'matchedRules'] } : {}),
    limitations: Array.isArray(rawEl.limitations) ? [...rawEl.limitations] : [],
  }));

  if (includeSet.has('rules') && elements.some((e) => e.matched)) {
    const ctx = typeof page.context === 'function' ? page.context() : null;
    if (ctx && typeof ctx.newCDPSession === 'function') {
      let cdp: Awaited<ReturnType<typeof ctx.newCDPSession>> | null = null;
      try {
        cdp = await ctx.newCDPSession(page);
        const sheetSources = new Map<string, string>();
        cdp.on('CSS.styleSheetAdded' as any, (evt: any) => {
          const header = evt?.header;
          if (header?.styleSheetId) {
            sheetSources.set(
              String(header.styleSheetId),
              String(header.sourceURL || (header.isInline ? 'inline:<style>' : 'stylesheet')),
            );
          }
        });
        await cdp.send('DOM.enable' as any);
        await cdp.send('CSS.enable' as any);
        const doc = (await cdp.send('DOM.getDocument' as any, { depth: 1 })) as { root?: { nodeId?: number } };
        const rootNodeId = doc?.root?.nodeId;
        if (typeof rootNodeId === 'number') {
          for (let i = 0; i < elements.length; i++) {
            const el = elements[i];
            if (!el.matched) continue;
            const querySelector = String((domSnapshot.elements[i] as any)?.cssPath || el.selector || '');
            if (!querySelector || querySelector.startsWith('text:')) {
              el.limitations.push('style_source_unconfirmed');
              continue;
            }
            try {
              const q = (await cdp.send('DOM.querySelector' as any, {
                nodeId: rootNodeId,
                selector: querySelector,
              })) as { nodeId?: number };
              if (!q?.nodeId) {
                el.limitations.push('style_source_unconfirmed');
                continue;
              }
              const matched = (await cdp.send('CSS.getMatchedStylesForNode' as any, {
                nodeId: q.nodeId,
              })) as {
                inlineStyle?: { cssProperties?: Array<{ name?: string; value?: string }> };
                matchedCSSRules?: Array<{
                  rule?: {
                    origin?: string;
                    styleSheetId?: string;
                    selectorList?: { text?: string };
                    style?: { cssProperties?: Array<{ name?: string; value?: string }> };
                    media?: Array<{ text?: string }>;
                  };
                }>;
              };
              const rulesOut: NonNullable<BrowserInspectElementResult['matchedRules']> = [];
              if (matched?.inlineStyle?.cssProperties?.length) {
                const propsMap: Record<string, string> = {};
                for (const p of matched.inlineStyle.cssProperties.slice(0, 20)) {
                  if (p.name && p.value) propsMap[p.name] = p.value;
                }
                if (Object.keys(propsMap).length > 0) {
                  rulesOut.push({
                    selector: 'element.style',
                    origin: 'inline',
                    source: 'inline:style-attribute',
                    properties: propsMap,
                  });
                }
              }
              for (const entry of (matched?.matchedCSSRules || []).slice(-12)) {
                const rule = entry?.rule;
                if (!rule || rule.origin === 'user-agent') continue;
                const propsMap: Record<string, string> = {};
                for (const p of (rule.style?.cssProperties || []).slice(0, 16)) {
                  if (p.name && p.value) propsMap[p.name] = p.value;
                }
                if (Object.keys(propsMap).length === 0) continue;
                const sheetId = String(rule.styleSheetId || '');
                const src = sheetSources.get(sheetId) || (rule.origin || 'stylesheet');
                rulesOut.push({
                  selector: String(rule.selectorList?.text || ''),
                  origin: String(rule.origin || 'regular'),
                  source: src,
                  properties: propsMap,
                  ...(rule.media?.length && rule.media[0]?.text ? { media: rule.media[0].text } : {}),
                });
              }
              el.matchedRules = rulesOut;
              if (rulesOut.length === 0 && domSnapshot.crossOriginStylesheets.length > 0) {
                el.limitations.push('style_source_unconfirmed');
              }
            } catch {
              el.limitations.push('style_source_unconfirmed');
            }
          }
        }
      } catch {
        globalLimitations.push('cdp_css_unavailable');
        for (const el of elements) {
          if (el.matched) {
            el.limitations.push('style_source_unconfirmed');
            el.unavailableFields = Array.from(new Set([...(el.unavailableFields || []), 'matchedRules', 'styleSources']));
          }
        }
      } finally {
        if (cdp) await cdp.detach().catch(() => {});
      }
    } else {
      globalLimitations.push('cdp_css_unavailable');
      for (const el of elements) {
        if (el.matched) {
          el.unavailableFields = Array.from(new Set([...(el.unavailableFields || []), 'matchedRules', 'styleSources']));
        }
      }
    }
  }

  // 3. Emit structured, Runtime-consumable evidence array directly from inspection results.
  const evidence: BrowserInspectEvidenceItem[] = [];
  if (domSnapshot.pageInfo.url) {
    evidence.push({
      target: 'page',
      attribute: 'url',
      value: domSnapshot.pageInfo.url,
      source: 'browser_inspect',
      pageVersion: meta.pageRevision,
      confidence: 'high',
      evidenceRole: 'environment',
    });
  }
  for (const el of elements) {
    const targetKey = el.selector || el.targetId;
    evidence.push({
      target: targetKey,
      attribute: 'matched',
      value: { matched: el.matched, matchCount: el.matchCount },
      source: 'browser_inspect',
      pageVersion: meta.pageRevision,
      confidence: 'high',
      evidenceRole: 'location',
      ...(el.elementInstance ? { elementInstance: el.elementInstance } : {}),
    });
    if (!el.matched) continue;
    if (el.dom) {
      evidence.push({
        target: targetKey,
        attribute: 'visibility',
        value: { visible: el.dom.visible, hiddenReason: el.dom.hiddenReason || null },
        source: 'browser_inspect',
        pageVersion: meta.pageRevision,
        confidence: 'high',
        evidenceRole: 'symptom',
        ...(el.elementInstance ? { elementInstance: el.elementInstance } : {}),
      });
    }
    if (el.box) {
      evidence.push({
        target: targetKey,
        attribute: 'box',
        value: el.box,
        source: 'browser_inspect',
        pageVersion: meta.pageRevision,
        confidence: 'high',
        evidenceRole: 'symptom',
        ...(el.elementInstance ? { elementInstance: el.elementInstance } : {}),
      });
    }
    if (el.parentLayout) {
      evidence.push({
        target: targetKey,
        attribute: 'parentLayout',
        value: el.parentLayout,
        source: 'browser_inspect',
        pageVersion: meta.pageRevision,
        confidence: 'high',
        evidenceRole: 'symptom',
        ...(el.elementInstance ? { elementInstance: el.elementInstance } : {}),
      });
    }
    if (el.computedStyles) {
      for (const [prop, val] of Object.entries(el.computedStyles).slice(0, 16)) {
        evidence.push({
          target: targetKey,
          attribute: `style.${prop}`,
          value: val,
          source: 'browser_inspect',
          pageVersion: meta.pageRevision,
          confidence: 'high',
          evidenceRole: 'cause',
          ...(el.elementInstance ? { elementInstance: el.elementInstance } : {}),
        });
      }
    }
    if (el.matchedRules && el.matchedRules.length > 0) {
      evidence.push({
        target: targetKey,
        attribute: 'matchedRules',
        value: el.matchedRules.slice(0, 8),
        source: 'browser_inspect',
        pageVersion: meta.pageRevision,
        confidence: 'high',
        evidenceRole: 'cause',
        ...(el.elementInstance ? { elementInstance: el.elementInstance } : {}),
      });
    }
  }

  return {
    tool: 'browser_inspect',
    readOnly: true,
    page: {
      url: domSnapshot.pageInfo.url,
      title: domSnapshot.pageInfo.title,
      tabId: meta.tabId,
      pageRevision: meta.pageRevision,
      ...(domSnapshot.pageInfo.viewport ? { viewport: domSnapshot.pageInfo.viewport } : {}),
    },
    elements,
    evidence,
    limitations: Array.from(new Set(globalLimitations)),
  };
}
