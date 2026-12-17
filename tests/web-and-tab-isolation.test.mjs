import test from 'node:test';
import assert from 'node:assert/strict';
import { fetchWithAuthorizedRedirects, fetchWeb, htmlToReadableText, parseBingSearchResults, runWebFetch, searchWeb } from '../dist/desktop/web-tools.js';

test('web batches preserve order, cap concurrency and retain per-item failures',async()=>{
  const signal=new AbortController().signal;
  const authorize=async scope=>{
    if(scope==='web:https://denied.example')throw Object.assign(new Error('Denied'),{code:'WEB_AUTH_DENIED'});
  };
  let active=0,peak=0;
  const fetchMock=async raw=>{
    const url=new URL(raw);
    active++;
    peak=Math.max(peak,active);
    await new Promise(resolve=>setTimeout(resolve,url.pathname==='/slow'?25:5));
    active--;
    if(url.pathname==='/blocked')return new Response('Forbidden',{status:403});
    if(url.pathname==='/history')return new Response('Server error',{status:500});
    return new Response('<title>Official release</title><main>GDP data</main>',{headers:{'content-type':'text/html'}});
  };
  const urls=['https://public.example/slow','https://public.example/blocked','https://public.example/data',
    'https://denied.example/', 'https://public.example/history'];
  const batch=await fetchWeb({urls},authorize,signal,fetchMock);
  assert.deepEqual(batch.items.map(item=>item.input),urls);
  assert.deepEqual(batch.items.map(item=>item.error?.code),[undefined,'access_blocked',undefined,'permission_denied','http_error']);
  assert.equal(batch.items[4].result.status,500);
  assert.match(batch.items[2].result.text,/GDP data/);
  assert.equal(peak,3);
  assert.throws(()=>fetchWeb({url:urls[0],urls},authorize,signal),/url/);
  const searches=await searchWeb({queries:['GDP','CPI']},authorize,signal,async()=>new Response('',{status:429}));
  assert.deepEqual(searches.items.map(item=>item.error.code),['rate_limited','rate_limited']);
});
import { DesktopHost } from '../dist/desktop/host.js';
import { buildTabContext } from '../dist/desktop/tabs.js';

function createMockTabs(initialTabs) {
  const map = new Map();
  let activeId = initialTabs[0]?.id ?? '';
  let nextSeq = 1;
  for (const item of initialTabs) {
    const tab = {
      id: item.id,
      url: item.url,
      title: item.title || '',
      revision: 1,
      navigations: [],
    };
    tab.view = {
      webContents: {
        getURL: () => tab.url,
        getTitle: () => tab.title,
        executeJavaScript: async () => null,
        executeJavaScriptInIsolatedWorld: async () => null,
      },
    };
    map.set(item.id, tab);
  }
  return {
    createdIds: [],
    selectedIds: [],
    get(id) {
      const t = map.get(id);
      if (!t) throw new Error(`未知标签页: ${id}`);
      return t;
    },
    state() {
      return [...map.values()].map((t) => ({ id: t.id, url: t.url, title: t.title, active: t.id === activeId }));
    },
    create(url = '', _opts = {}) {
      const id = `work-${nextSeq++}`;
      this.createdIds.push(id);
      const tab = { id, url, title: '', revision: 1, navigations: [] };
      tab.view = {
        webContents: {
          getURL: () => tab.url,
          getTitle: () => tab.title,
          executeJavaScript: async () => null,
          executeJavaScriptInIsolatedWorld: async () => null,
        },
      };
      map.set(id, tab);
      return id;
    },
    get active() {
      return activeId;
    },
    select(id) {
      this.get(id);
      activeId = id;
      this.selectedIds.push(id);
    },
    async navigate(id, url) {
      const t = this.get(id);
      t.url = url;
      t.title = `Title for ${url}`;
      t.revision += 1;
      t.navigations.push(url);
    },
  };
}

test('parseBingSearchResults extracts and unwraps Bing redirect links', () => {
  const target = 'https://docs.github.com/en/authentication';
  const encoded = 'a1' + Buffer.from(target, 'utf8').toString('base64').replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  const html = `
    <ol id="b_results">
      <li class="b_algo">
        <h2><a href="https://www.bing.com/ck/a?!&&p=123&u=${encoded}">About <b>authentication</b> to GitHub</a></h2>
        <div class="b_caption"><p>Your session will expire after two weeks of inactivity.</p></div>
      </li>
    </ol>
  `;
  const results = parseBingSearchResults(html);
  assert.equal(results.length, 1);
  assert.equal(results[0].url, target);
  assert.equal(results[0].title, 'About authentication to GitHub');
  assert.match(results[0].snippet, /two weeks of inactivity/);
});

test('htmlToReadableText strips scripts/styles and preserves paragraphs', () => {
  const { title, text } = htmlToReadableText(`
    <html><head><title>GitHub &amp; Cookies</title><style>body{color:red}</style></head>
    <body><script>alert(1)</script><h1>Header</h1><p>First paragraph.</p><p>Second &nbsp; line.</p></body></html>
  `);
  assert.equal(title, 'GitHub & Cookies');
  assert.equal(text, 'Header\nFirst paragraph.\nSecond line.');
});

test('DesktopHost reuses single workTabId for repeated background navigation and protects user tab on cross-origin browser_navigate', async () => {
  const tabs = createMockTabs([{ id: 'user-gh', url: 'https://github.com/zhanghang2017', title: 'GitHub' }]);
  const host = new DesktopHost(tabs, () => {}, () => {}, () => false, undefined, [], () => true);

  host.register({ runId: 'run-1', chatId: 'chat-1', tabId: 'user-gh' });

  // browser_open creates 1 background work tab
  const s1 = await host.execute('browser.run', { runId: 'run-1', name: 'browser_open', args: { url: 'https://docs.example/session' } });
  assert.equal(s1.result.tabId, 'work-1');
  assert.equal(tabs.createdIds.length, 1);

  // browser_navigate reuses work-1 without creating another tab
  const s2 = await host.execute('browser.run', { runId: 'run-1', name: 'browser_navigate', args: { url: 'https://docs.example/user-session' } });
  assert.equal(s2.result.tabId, 'work-1');
  assert.equal(tabs.createdIds.length, 1);

  // Select user tab, then cross-origin browser_navigate should NOT overwrite user-gh
  await host.execute('browser.run', { runId: 'run-1', name: 'browser_select', args: { tabId: 'user-gh' } });
  const nav = await host.execute('browser.run', {
    runId: 'run-1',
    name: 'browser_navigate',
    args: { url: 'https://docs.github.com/en/authentication' },
  });
  assert.equal(nav.result.routedToWorkTab, true);
  assert.equal(nav.result.tabId, 'work-1');
  assert.equal(tabs.get('user-gh').url, 'https://github.com/zhanghang2017');
  assert.equal(tabs.get('work-1').url, 'https://docs.github.com/en/authentication');
});

test('web_search and web_fetch run headless without creating or mutating browser tabs', async () => {
  const tabs = createMockTabs([{ id: 'user-gh', url: 'https://github.com/zhanghang2017', title: 'GitHub' }]);
  const host = new DesktopHost(tabs, () => {}, () => {}, () => false, undefined, [], () => true);
  host.register({ runId: 'run-2', chatId: 'chat-2', tabId: 'user-gh' });
  const analysis = await host.execute('workspace.status', { runId: 'run-2' });
  assert.equal(analysis.available, false);

  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url) => {
    const href = String(url);
    if (href.includes('bing.com/search')) {
      return new Response(
        '<ol><li class="b_algo"><h2><a href="https://docs.github.com/en/cookies">GitHub Cookies</a></h2><div class="b_caption"><p>Cookie details</p></div></li></ol>',
        { status: 200, headers: { 'content-type': 'text/html; charset=utf-8' } },
      );
    }
    return new Response('<html><head><title>Cookies</title></head><body><p>user_session lasts 14 days.</p></body></html>', {
      status: 200,
      headers: { 'content-type': 'text/html; charset=utf-8' },
    });
  };

  try {
    const searchRes = await host.execute('browser.run', { runId: 'run-2', name: 'web_search', args: { query: 'github cookies' } });
    assert.equal(searchRes.result.results.length, 1);
    assert.equal(searchRes.result.results[0].url, 'https://docs.github.com/en/cookies');

    const fetchRes = await host.execute('browser.run', {
      runId: 'run-2',
      name: 'web_fetch',
      args: { url: 'https://docs.github.com/en/cookies' },
    });
    assert.equal(fetchRes.result.title, 'Cookies');
    assert.match(fetchRes.result.text, /user_session lasts 14 days/);

    assert.equal(tabs.createdIds.length, 0);
    assert.equal(tabs.get('user-gh').url, 'https://github.com/zhanghang2017');
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test('sending code to Modal requires approval even in full access mode',async()=>{
  const tabs=createMockTabs([{id:'source',url:'https://www.stats.gov.cn',title:'GDP release'}]);
  let uploaded=false;
  const sandbox={execute:async ({authorize})=>{
    await authorize();
    uploaded=true;
    return {ok:true};
  }};
  const host=new DesktopHost(tabs,()=>{},()=>{},()=>false,undefined,[],()=>true,
    undefined,undefined,undefined,{},sandbox);
  host.register({runId:'cloud-run',chatId:'cloud-chat',tabId:'source'});
  const execution=host.execute('workspace.exec',{runId:'cloud-run',code:'print(1)'});
  assert.equal(host.permission.critical,true);
  assert.match(host.permission.detail,/Modal/);
  host.grantPending();
  assert.equal(uploaded,false);
  host.permission.resolve('deny');
  await assert.rejects(execution,{code:'WEB_AUTH_DENIED'});
  assert.equal(uploaded,false);
});

test('browser_open opens in background by default and supports activate=true (reusing blank newtab)', async () => {
  // 1. Blank newtab gets reused in foreground when activate=true
  const blankTabs = createMockTabs([{ id: 'blank-1', url: 'dv://newtab', title: '新标签页' }]);
  const hostBlank = new DesktopHost(blankTabs, () => {}, () => {}, () => false, undefined, [], () => true);
  hostBlank.register({ runId: 'run-open-1', chatId: 'chat-open-1', tabId: 'blank-1' });
  const openReused = await hostBlank.execute('browser.run', {
    runId: 'run-open-1',
    name: 'browser_open',
    args: { url: 'https://www.stats.gov.cn', activate: true },
  });
  assert.equal(openReused.result.tabId, 'blank-1');
  assert.equal(openReused.result.url, 'https://www.stats.gov.cn/');
  assert.equal(openReused.result.title, 'Title for https://www.stats.gov.cn/');
  assert.equal(openReused.result.active, true);
  assert.equal(openReused.tabContext.length, 1);
  assert.deepEqual(openReused.tabContext[0], { id: 'blank-1', origin: 'https://www.stats.gov.cn', active: true });
  assert.equal(blankTabs.createdIds.length, 0);

  // 2. Non-blank user tab opens in background by default without select(); activate=true opens in foreground
  const busyTabs = createMockTabs([{ id: 'user-gh', url: 'https://github.com/zhanghang2017', title: 'GitHub' }]);
  const hostBusy = new DesktopHost(busyTabs, () => {}, () => {}, () => false, undefined, [], () => true);
  hostBusy.register({ runId: 'run-open-2', chatId: 'chat-open-2', tabId: 'user-gh' });

  const openBg = await hostBusy.execute('browser.run', {
    runId: 'run-open-2',
    name: 'browser_open',
    args: { url: 'https://example.org' },
  });
  assert.equal(openBg.result.tabId, 'work-1');
  assert.equal(openBg.result.active, false);
  assert.equal(busyTabs.selectedIds.length, 0);

  const openFg = await hostBusy.execute('browser.run', {
    runId: 'run-open-2',
    name: 'browser_open',
    args: { url: 'https://www.stats.gov.cn', activate: true },
  });
  assert.equal(openFg.result.tabId, 'work-2');
  assert.equal(openFg.result.active, true);
});

test('fetchWithAuthorizedRedirects authorizes every hop before sending requests and enforces 5-hop limit', async () => {
  const seenRequests = [];
  const seenAuth = [];
  const mockFetch = async (url, init) => {
    assert.equal(init.redirect, 'manual');
    seenRequests.push(String(url));
    if (String(url).startsWith('https://a.example')) {
      return new Response('', { status: 302, headers: { location: 'https://b.example/secret' } });
    }
    if (String(url).startsWith('https://b.example')) {
      return new Response('', { status: 302, headers: { location: 'https://c.example/final' } });
    }
    return new Response('<html><title>Final</title><body>ok</body></html>', {
      status: 200,
      headers: { 'content-type': 'text/html' },
    });
  };

  // Deny hop 2 (https://b.example) -> must NOT send fetch to b.example
  await assert.rejects(
    () =>
      runWebFetch(
        { url: 'https://a.example/start' },
        async (scope) => {
          seenAuth.push(scope);
          if (scope === 'web:https://b.example') throw new Error('用户拒绝授权');
        },
        new AbortController().signal,
        mockFetch,
      ),
    /用户拒绝授权/,
  );
  assert.deepEqual(seenAuth, ['web:https://a.example', 'web:https://b.example']);
  assert.deepEqual(seenRequests, ['https://a.example/start']);

  // Exceeding 5 redirects fails cleanly
  let hopCount = 0;
  const loopFetch = async () => {
    hopCount += 1;
    return new Response('', { status: 302, headers: { location: `https://hop${hopCount}.example/next` } });
  };
  await assert.rejects(
    () =>
      fetchWithAuthorizedRedirects(
        'https://hop0.example/start',
        {},
        async () => {},
        new AbortController().signal,
        'test',
        loopFetch,
        5,
      ),
    /重定向次数超过上限/,
  );
});

test('buildTabContext only includes target tab id and HTTP(S) origin; browser_open preserves blank foreground tab and recreates workTab if activated', async () => {
  const ctx = buildTabContext(
    [
      { id: 't1', url: 'https://mail.example.com/inbox?token=secret#hash', title: 'Private Inbox' },
      { id: 't2', url: 'https://www.stats.gov.cn/sj/zxfb/?page=1', title: '国家统计局' },
    ],
    't2',
  );
  assert.deepEqual(ctx, [{ id: 't2', origin: 'https://www.stats.gov.cn', active: true }]);

  const tabs = createMockTabs([
    { id: 'blank-fg', url: 'dv://newtab', title: '新标签页' },
    { id: 'other-bg', url: 'https://secret.internal/path?k=1', title: 'Secret' },
  ]);
  const host = new DesktopHost(tabs, () => {}, () => {}, () => false, undefined, [], () => true);
  host.register({ runId: 'run-bg-1', chatId: 'chat-bg-1', tabId: 'blank-fg' });

  // browser_open must NOT hijack blank-fg
  const s1 = await host.execute('browser.run', { runId: 'run-bg-1', name: 'browser_open', args: { url: 'https://docs.example/first' } });
  assert.equal(s1.result.tabId, 'work-1');
  assert.equal(tabs.get('blank-fg').url, 'dv://newtab');

  // If user activates work-1 to foreground, next browser_open must create a new background tab work-2
  tabs.select('work-1');
  const s2 = await host.execute('browser.run', { runId: 'run-bg-1', name: 'browser_open', args: { url: 'https://docs.example/second' } });
  assert.equal(s2.result.tabId, 'work-2');
});

