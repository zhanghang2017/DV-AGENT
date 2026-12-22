import test from 'node:test';
import assert from 'node:assert/strict';
import { DesktopHost } from '../dist/desktop/host.js';
import { BrowserTools, browserTools } from '../dist/desktop/browser-tools.js';
import { buildTabContext } from '../dist/desktop/tabs.js';
import { matchingShareableTabs, mentionQuery, MAX_SHARED_TABS } from '../dist/ui/tab-picker.js';

function createMockTabs(initialTabs) {
  const items = initialTabs.map((item) => {
    const tab = {
      id: item.id,
      url: item.url,
      title: item.title || '',
      favicon: item.favicon || '',
      hidden: Boolean(item.hidden),
      revision: 1,
      scriptHandler: item.scriptHandler,
    };
    tab.view = {
      webContents: {
        isDestroyed: () => false,
        getURL: () => tab.url,
        getTitle: () => tab.title,
        executeJavaScript: async () => null,
        executeJavaScriptInIsolatedWorld: async (_worldId, scripts) => {
          if (typeof tab.scriptHandler === 'function') {
            return tab.scriptHandler(scripts[0].code, tab);
          }
          return null;
        },
      },
    };
    return tab;
  });

  return {
    items,
    active: items[0]?.id ?? '',
    get(id = this.active) {
      const found = items.find((t) => t.id === id);
      if (!found) throw new Error(`目标标签已关闭: ${id}`);
      return found;
    },
    state() {
      return items.filter((t) => !t.hidden).map((t) => ({
        id: t.id,
        url: t.url,
        title: t.title,
        favicon: t.favicon,
        active: t.id === this.active,
      }));
    },
    select(id) {
      this.get(id);
      this.active = id;
    },
    remove(id) {
      const idx = items.findIndex((t) => t.id === id);
      if (idx >= 0) items.splice(idx, 1);
    },
  };
}

test('tab-picker: mentionQuery handles @ prefix boundaries and ignores emails', () => {
  assert.deepEqual(mentionQuery('@git', 4), { query: 'git', start: 0, end: 4 });
  assert.deepEqual(mentionQuery('对比 @doc', 7), { query: 'doc', start: 3, end: 7 });
  assert.equal(mentionQuery('user@example.com', 16), null);
  assert.equal(mentionQuery('普通文本', 4), null);
});

test('tab-picker: matchingShareableTabs filters active/internal tabs and enforces max 10 limit', () => {
  const tabs = [
    { id: 't1', title: '当前页', url: 'https://a.example.com/1' },
    { id: 't2', title: '定价文档', url: 'https://b.example.com/pricing', favicon: 'https://b.example.com/favicon.ico' },
    { id: 't3', title: '内部设置', url: 'dv://settings' },
    { id: 't4', title: 'API 文档', url: 'https://c.example.com/docs' },
  ];
  const matched = matchingShareableTabs(tabs, 't1', ['t2'], '文档');
  assert.equal(matched.length, 2);
  assert.equal(matched[0].id, 't2');
  assert.equal(matched[0].isShared, true);
  assert.equal(matched[1].id, 't4');
  assert.equal(matched[1].isShared, false);

  const fullShared = Array.from({ length: MAX_SHARED_TABS }, (_, i) => `s${i}`);
  const capped = matchingShareableTabs(tabs, 't1', fullShared, '');
  assert.equal(capped.every((t) => t.disabled === true), true);
});

test('tabs: buildTabContext isolates by default and revokes shared grants on origin drift or close', () => {
  const raw = [
    { id: 't1', url: 'https://a.example.com/home', title: 'Home' },
    { id: 't2', url: 'https://b.example.com/pricing', title: 'Pricing' },
    { id: 't3', url: 'https://c.example.com/secret', title: 'Secret' },
  ];
  assert.deepEqual(buildTabContext(raw, 't1'), [
    { id: 't1', origin: 'https://a.example.com', active: true },
  ]);
  const shared = buildTabContext(raw, 't1', [
    { id: 't2', grantedOrigin: 'https://b.example.com' },
    { id: 't3', grantedOrigin: 'https://other.example.com' },
    { id: 'missing', grantedOrigin: 'https://d.example.com' },
  ]);
  assert.deepEqual(shared, [
    { id: 't1', origin: 'https://a.example.com', active: true },
    { id: 't2', origin: 'https://b.example.com', title: 'Pricing', active: false, shared: true },
  ]);
});

test('host: sharedTabGrants allow cross-tab extraction and auto-revoke on origin change', async () => {
  const tabs = createMockTabs([
    {
      id: 't1',
      url: 'https://a.example.com',
      title: 'Page A',
      scriptHandler: () => ({ url: 'https://a.example.com', title: 'Page A', tables: [], links: [] }),
    },
    {
      id: 't2',
      url: 'https://b.example.com/pricing',
      title: 'Page B',
      scriptHandler: () => ({
        url: 'https://b.example.com/pricing',
        title: 'Page B',
        tables: [{ caption: 'Plans', headers: ['Tier', 'Price'], rows: [['Pro', '$20']], totalRows: 1, truncated: false }],
        links: [],
      }),
    },
    {
      id: 't3',
      url: 'https://private.example.com',
      title: 'Private',
    },
  ]);

  const host = new DesktopHost(tabs, () => {}, () => {}, () => false, undefined, undefined, () => true);
  host.setBrowserProvider({
    listTools: async () => [{ name: 'browser_snapshot', inputSchema: {} }],
    call: async (target, name) => {
      if (name === 'browser_snapshot' && target.tabId === 't2') {
        return { source: 'official_playwright_mcp', tool: name, tabId: target.tabId, executionState: 'completed', content: [{ type: 'text', text: 'Plans: Pro $20' }] };
      }
      return { source: 'official_playwright_mcp', tool: name, tabId: target.tabId, executionState: 'completed', content: [{ type: 'text', text: 'Page A' }] };
    },
    release: async () => {},
  });
  host.execute('run.register', {
    runId: 'r1',
    chatId: 'c1',
    tabId: 't1',
    sharedTabGrants: [{ id: 't2', grantedOrigin: 'https://b.example.com' }],
  });

  const ok = await host.execute('browser.run', {
    runId: 'r1',
    name: 'browser_snapshot',
    args: { tabId: 't2' },
  });
  assert.ok(ok.result.content[0].text.includes('Plans'));
  assert.equal(ok.tabId, 't1');
  assert.equal(ok.tabContext.some((t) => t.id === 't2' && t.shared), true);

  // Unshared private tab is blocked from selection and cross-tab snapshot
  await assert.rejects(
    host.execute('browser.run', { runId: 'r1', name: 'browser_tabs', args: { action: 'select', index: 2 } }),
    /超出已授权范围|未授权/,
  );
  await assert.rejects(
    host.execute('browser.run', { runId: 'r1', name: 'browser_snapshot', args: { tabId: 't3' } }),
    /未授权/,
  );

  // Origin change automatically revokes t2 grant
  tabs.get('t2').url = 'https://evil.example.com/phish';
  await assert.rejects(
    host.execute('browser.run', { runId: 'r1', name: 'browser_snapshot', args: { tabId: 't2' } }),
    /自动失效/,
  );
  await assert.rejects(
    host.execute('browser.run', { runId: 'r1', name: 'browser_tabs', args: { action: 'select', index: 1 } }),
    /超出已授权范围|自动失效/,
  );
});

test('browserTools: unified catalog exposes official MCP tools without legacy duplicates', async () => {
  const { buildUnifiedBrowserCatalog } = await import('../dist/desktop/browser-tools.js');
  const unified = buildUnifiedBrowserCatalog([
    { name: 'browser_snapshot', description: 'Page snapshot', inputSchema: { type: 'object', properties: {} } },
    { name: 'browser_click', description: 'Click', inputSchema: { type: 'object', properties: { target: { type: 'string' } }, required: ['target'] } },
  ]);
  const names = unified.map((t) => t.function.name);
  assert.equal(new Set(names).size, names.length, 'Catalog must not contain duplicate tool names');
  assert.equal(names.includes('browser_snapshot'), true);
  assert.equal(names.includes('browser_click'), true);
  assert.equal(names.includes('web_search'), true);
  assert.equal(names.includes('web_fetch'), true);
  assert.equal(names.includes('readImage'), true);
  assert.equal(names.includes('browser_read'), false);
  assert.equal(names.includes('browser_extract_tables'), false);
  assert.equal(names.includes('browser_extract_links'), false);
});
