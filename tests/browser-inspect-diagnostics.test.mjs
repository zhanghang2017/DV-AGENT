import test from 'node:test';
import assert from 'node:assert/strict';
import { inspectPageTargets } from '../dist/desktop/browser-inspect.js';
import { getBrowserToolCapabilities, OFFICIAL_READONLY_TOOLS } from '../dist/desktop/tool-capabilities.js';
import { buildUnifiedBrowserCatalog } from '../dist/desktop/browser-tools.js';

function createMockPage(snapshotPayload, { cdpRulesBySelector = {}, cdpFail = false } = {}) {
  const listeners = new Map();
  const cdpSession = {
    on(event, fn) {
      listeners.set(event, fn);
    },
    async send(method, params) {
      if (cdpFail) throw new Error('CDP CSS unavailable');
      if (method === 'CSS.enable') {
        const cb = listeners.get('CSS.styleSheetAdded');
        if (cb) {
          cb({ header: { styleSheetId: 'sheet-1', sourceURL: 'https://app.test/styles.css', isInline: false } });
        }
        return {};
      }
      if (method === 'DOM.enable') return {};
      if (method === 'DOM.getDocument') return { root: { nodeId: 1 } };
      if (method === 'DOM.querySelector') {
        return { nodeId: cdpRulesBySelector[params.selector] ? 42 : 0 };
      }
      if (method === 'CSS.getMatchedStylesForNode') {
        const matched = Object.values(cdpRulesBySelector)[0];
        return matched || { matchedCSSRules: [] };
      }
      return {};
    },
    async detach() {},
  };

  return {
    isClosed: () => false,
    context: () => ({
      newCDPSession: async () => cdpSession,
    }),
    async evaluate(_fn, _arg) {
      return snapshotPayload;
    },
  };
}

test('browser_inspect is registered as readonly, non-mutating, evidence-eligible in unified catalog', () => {
  const caps = getBrowserToolCapabilities('browser_inspect');
  assert.equal(caps.access, 'read');
  assert.equal(caps.mutatesPage, false);
  assert.equal(caps.evidenceEligible, true);
  assert.equal(caps.workerAllowed, true);
  assert.equal(caps.deferred, false);
  assert.ok(OFFICIAL_READONLY_TOOLS.has('browser_inspect'));

  const catalog = buildUnifiedBrowserCatalog([]);
  const entry = catalog.find((t) => t.function.name === 'browser_inspect');
  assert.ok(entry, 'browser_inspect must be present in unified browser tool catalog');
  assert.equal(entry.capabilities.access, 'read');
});

test('inspectPageTargets returns multi-target DOM, box, computedStyles, CDP matchedRules, ancestors, viewport, and structured evidence', async () => {
  const page = createMockPage(
    {
      pageInfo: {
        url: 'https://app.test/dashboard',
        title: 'Dashboard',
        viewport: { width: 1440, height: 900, scrollX: 0, scrollY: 0, devicePixelRatio: 2 },
      },
      elements: [
        {
          targetId: '#cta',
          selector: '#cta',
          matched: true,
          matchCount: 1,
          cssPath: '#cta',
          dom: { tagName: 'button', id: 'cta', classList: ['btn', 'hidden'], visible: false, hiddenReason: 'display:none', textPreview: 'Save' },
          box: { x: 0, y: 0, width: 0, height: 0, top: 0, left: 0, right: 0, bottom: 0, inViewport: false },
          computedStyles: { display: 'none', color: 'rgb(255, 255, 255)' },
          ancestors: [{ tagName: 'div', id: 'toolbar', display: 'flex', overflow: 'hidden', width: 800, height: 48 }],
          limitations: ['hidden_element:display:none'],
        },
        {
          targetId: '#missing',
          selector: '#missing',
          matched: false,
          matchCount: 0,
          cssPath: '',
          limitations: ['element_not_found'],
        },
      ],
      crossOriginStylesheets: ['https://cdn.other.test/theme.css'],
    },
    {
      cdpRulesBySelector: {
        '#cta': {
          inlineStyle: { cssProperties: [{ name: 'opacity', value: '0.8' }] },
          matchedCSSRules: [
            {
              rule: {
                origin: 'regular',
                styleSheetId: 'sheet-1',
                selectorList: { text: '.btn.hidden' },
                style: { cssProperties: [{ name: 'display', value: 'none' }] },
              },
            },
          ],
        },
      },
    },
  );

  const res = await inspectPageTargets(
    page,
    {
      targets: ['#cta', '#missing'],
      include: ['geometry', 'parentLayout', 'computedStyles', 'matchedRules', 'styleSources'],
    },
    { tabId: 'tab-1', pageRevision: 3 },
  );

  assert.equal(res.tool, 'browser_inspect');
  assert.equal(res.readOnly, true);
  assert.equal(res.page.tabId, 'tab-1');
  assert.equal(res.page.pageRevision, 3);
  assert.equal(res.elements.length, 2);

  const cta = res.elements[0];
  assert.equal(cta.matched, true);
  assert.equal(cta.dom.visible, false);
  assert.equal(cta.dom.hiddenReason, 'display:none');
  assert.ok(cta.limitations.includes('hidden_element:display:none'));
  assert.equal(cta.matchedRules.length, 2);
  assert.equal(cta.matchedRules[1].source, 'https://app.test/styles.css');

  const missing = res.elements[1];
  assert.equal(missing.matched, false);
  assert.ok(missing.limitations.includes('element_not_found'));
  assert.ok(Array.isArray(missing.unavailableFields) && missing.unavailableFields.includes('matchedRules'));

  // Cross-origin stylesheet capability boundary explicitly surfaced
  assert.ok(res.limitations.some((l) => l.startsWith('cross_origin_stylesheet:')));

  // Structured runtime-consumable evidence emitted with evidenceRole
  const displayEv = res.evidence.find((e) => e.target === '#cta' && e.attribute === 'style.display' && e.value === 'none');
  assert.ok(displayEv);
  assert.equal(displayEv.evidenceRole, 'cause');
  assert.ok(!res.evidence.some((e) => e.target === '#missing' && e.evidenceRole === 'cause'));
});

test('inspectPageTargets degrades gracefully and reports style_source_unconfirmed when CDP CSS fails', async () => {
  const page = createMockPage(
    {
      pageInfo: { url: 'https://app.test/fallback', title: 'Fallback' },
      elements: [
        {
          targetId: '#box',
          selector: '#box',
          matched: true,
          matchCount: 1,
          cssPath: '#box',
          dom: { tagName: 'div', visible: true },
          computedStyles: { display: 'block' },
          limitations: [],
        },
      ],
      crossOriginStylesheets: [],
    },
    { cdpFail: true },
  );

  const res = await inspectPageTargets(page, { selector: '#box' }, { tabId: 'tab-2', pageRevision: 1 });
  assert.ok(res.limitations.includes('cdp_css_unavailable'));
  assert.ok(res.elements[0].limitations.includes('style_source_unconfirmed'));
  assert.equal(res.elements[0].computedStyles.display, 'block');
});
