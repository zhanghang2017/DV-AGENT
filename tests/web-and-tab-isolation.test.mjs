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
    get items() { return [...map.values()]; },
    close(id) { map.delete(id); },
    publishBackground(id) { this.get(id).hidden = false; },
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
      const tab = { id, url, title: '', revision: 1, navigations: [], hidden: _opts.hidden, agentWork: _opts.agentWork };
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

function autoApproveBrowserOps(hostRef) {
  return () => {
    const h = hostRef.current;
    if (!h) return;
    for (const p of h.pendingPermissions()) {
      if (p.scope.startsWith('browser-op:')) h.answer(p.id, 'once');
    }
  };
}

test('DesktopHost manages agent tabs via browser_tabs and navigates via official Playwright MCP', async () => {
  const tabs = createMockTabs([{ id: 'user-gh', url: 'https://github.com/zhanghang2017', title: 'GitHub' }]);
  const ref = { current: null };
  const host = new DesktopHost(tabs, autoApproveBrowserOps(ref), () => {}, () => false, undefined, [], () => true);
  ref.current = host;
  host.builtinMcp.register({
    id: 'playwright', name: 'Playwright MCP', version: '0.0.88', status: 'ready',
    connect: async () => {}, listTools: async () => [],
    call: async (target, name, callArgs) => {
      if (name === 'browser_navigate') await tabs.navigate(target.tabId, callArgs.url);
      return { source: 'official_playwright_mcp', tool: name, tabId: target.tabId, content: [{ type: 'text', text: 'ok' }] };
    },
    release: async () => {}, dispose: async () => {},
  });

  host.register({ runId: 'run-1', chatId: 'chat-1', tabId: 'user-gh' });

  // browser_tabs(new) creates 1 agent tab without hijacking user-gh
  const s1 = await host.execute('browser.run', { runId: 'run-1', name: 'browser_tabs', args: { action: 'new', url: 'https://docs.example/session' } });
  assert.equal(s1.result.tabId, 'work-1');
  assert.equal(tabs.createdIds.length, 1);

  // browser_navigate reuses active agent tab work-1 without creating another tab
  const s2 = await host.execute('browser.run', { runId: 'run-1', name: 'browser_navigate', args: { url: 'https://docs.example/user-session' } });
  assert.equal(s2.result.url, 'https://docs.example/user-session');
  assert.equal(tabs.createdIds.length, 1);
  assert.equal(tabs.get('user-gh').url, 'https://github.com/zhanghang2017');
  assert.equal(tabs.get('work-1').url, 'https://docs.example/user-session');
});

test('runtime research and explicit opening bind official navigation to separate tabs', async () => {
  for (const environment of ['work', 'open']) {
    const tabs = createMockTabs([{id: 'source', url: 'https://example.org/reading'}]);
    const ref = {current: null};
    const host = new DesktopHost(tabs, autoApproveBrowserOps(ref), () => {}, () => false, undefined, [], () => true);
    ref.current = host;
    host.builtinMcp.register({
      id: 'playwright', name: 'Playwright MCP', version: 'test', status: 'ready',
      connect: async () => {}, listTools: async () => [], release: async () => {}, dispose: async () => {},
      call: async (target, name, args) => {
        await tabs.navigate(target.tabId, args.url);
        return {content: []};
      },
    });
    host.register({runId: 'context-test', chatId: 'chat', tabId: 'source'});
    const response = await host.execute('browser.run', {runId: 'context-test', environment,
      name: 'browser_navigate', args: {url: 'https://www.stats.gov.cn/'}});
    assert.equal(tabs.get('source').url, 'https://example.org/reading');
    assert.equal(tabs.get(response.tabId).url, 'https://www.stats.gov.cn/');
    assert.equal(tabs.active, environment === 'open' ? response.tabId : 'source');
    assert.equal(Boolean(tabs.get(response.tabId).hidden), environment === 'work');
  }
});

test('batch rendering reuses one hidden tab and preserves per-page content and HTTP failures', async t => {
  const tabs = createMockTabs([{id: 'source', url: 'https://example.org/reading'}]);
  const host = new DesktopHost(tabs, () => {}, () => {}, () => false, undefined, [], () => true);
  host.register({runId: 'batch', chatId: 'chat', tabId: 'source'});
  t.mock.method(globalThis, 'fetch', async url => String(url).endsWith('/403')
    ? new Response('Forbidden', {status: 403})
    : new Response('<div id="app"></div><script src="/app.js"></script>', {headers: {'content-type': 'text/html'}}));
  const create = tabs.create.bind(tabs);
  t.mock.method(tabs, 'create', (...args) => {
    const id = create(...args);
    const tab = tabs.get(id);
    tab.view.webContents.executeJavaScriptInIsolatedWorld = async () => '<article>Rendered ' + tab.url + '</article>';
    return id;
  });
  const urls = ['a','403','b'].map(path => 'https://example.org/' + path);
  const response = await host.execute('browser.run', {runId: 'batch', name: 'web_fetch', args: {urls}});
  assert.equal(tabs.active, 'source');
  assert.equal(tabs.createdIds.length, 1);
  assert.deepEqual(response.result.items.map(item => item.result.contentStatus), ['usable','blocked','usable']);
  for (const index of [0,2]) assert.ok(response.result.items[index].result.text.includes(urls[index]));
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

test('standard isolated Modal execution runs without approval while extra packages require non-critical authorization',async()=>{
  const tabs=createMockTabs([{id:'source',url:'https://www.stats.gov.cn',title:'GDP release'}]);
  let runs=0;
  const sandbox={execute:async ({authorize})=>{
    await authorize();
    runs+=1;
    return {ok:true};
  }};
  const host=new DesktopHost(tabs,()=>{},()=>{},()=>false,undefined,[],()=>true,
    undefined,undefined,{},sandbox);
  host.register({runId:'cloud-run',chatId:'cloud-chat',tabId:'source'});
  const directRes=await host.execute('workspace.exec',{runId:'cloud-run',code:'print(1)'});
  assert.equal(directRes.ok,true);
  assert.equal(runs,1);
  assert.equal(host.permission,undefined);

  const restrictedHost=new DesktopHost(tabs,()=>{},()=>{},()=>false,undefined,[],()=>false,
    undefined,undefined,{},sandbox);
  restrictedHost.register({runId:'cloud-run-2',chatId:'cloud-chat',tabId:'source'});
  const execution=restrictedHost.execute('workspace.exec',{runId:'cloud-run-2',code:'print(1)',packages:['scipy']});
  assert.equal(restrictedHost.permission.critical,false);
  assert.match(restrictedHost.permission.detail,/Modal/);
  restrictedHost.permission.resolve('deny');
  await assert.rejects(execution,{code:'WEB_AUTH_DENIED'});
  assert.equal(runs,1);
});

test('browser_tabs(new) preserves user focus and never overwrites the blank foreground tab', async () => {
  const tabs = createMockTabs([{ id: 'blank', url: 'dv://newtab' }]);
  const ref = { current: null };
  const host = new DesktopHost(tabs, autoApproveBrowserOps(ref), () => {}, () => false, undefined, [], () => true);
  ref.current = host;
  const url = 'https://docs.example/guide';
  host.register({ runId: 'ordinary', chatId: 'chat', tabId: 'blank' });
  const created = await host.execute('browser.run', { runId: 'ordinary', name: 'browser_tabs', args: { action: 'new', url } });
  assert.equal(created.result.tabId, 'work-1');
  assert.equal(tabs.active, 'blank');
  assert.equal(tabs.get('blank').url, 'dv://newtab');
  assert.deepEqual(tabs.selectedIds, []);
  host.finish('ordinary');
});

test('blocked resources are not retried by changing protocols and other authorized pages remain usable', async () => {
  const tabs = createMockTabs([{ id: 'user', url: 'https://portal.example/form' }]);
  const ref = { current: null };
  const host = new DesktopHost(tabs, autoApproveBrowserOps(ref), () => {}, () => false, undefined, [], () => true);
  ref.current = host;
  host.builtinMcp.register({
    id: 'playwright', name: 'Playwright MCP', version: '0.0.88', status: 'ready',
    connect: async () => {}, listTools: async () => [],
    call: async (target, name, callArgs) => {
      if (name === 'browser_navigate') await tabs.navigate(target.tabId, callArgs.url);
      return { source: 'official_playwright_mcp', tool: name, tabId: target.tabId, content: [{ type: 'text', text: 'ok' }] };
    },
    release: async () => {}, dispose: async () => {},
  });
  host.register({ runId: 'r', chatId: 'c', tabId: 'user' });
  const original = globalThis.fetch;
  const calls = [];
  globalThis.fetch = async raw => {
    const url = new URL(raw);
    calls.push(url.href);
    return new Response(url.pathname === '/denied' ? 'Forbidden' : 'Reference text', {
      status: url.pathname === '/denied' ? 403 : 200
    });
  };
  try {
    const run = (name, args) => host.execute('browser.run', { runId: 'r', name, args });
    const first = await run('web_fetch', { url: 'https://portal.example/denied' });
    assert.equal(first.result.contentStatus, 'blocked');
    assert.equal(first.result.text, '');
    await assert.rejects(run('web_fetch', { url: 'http://portal.example/denied' }), { code: 'WEB_TARGET_BLOCKED' });
    await assert.rejects(run('browser_navigate', { url: 'https://portal.example/denied' }), { code: 'WEB_TARGET_BLOCKED' });
    await host.execute('research.preference', { runId: 'r', mode: 'only', sources: ['https://portal.example/reference'] });
    assert.equal((await run('web_fetch', { url: 'https://portal.example/reference' })).result.contentStatus, 'usable');
    await assert.rejects(run('web_fetch', { url: 'https://portal.example/other' }), { code: 'WEB_SOURCE_OUT_OF_SCOPE' });
    await run('browser_tabs', { action: 'new' });
    const navRef = await run('browser_navigate', { url: 'https://portal.example/reference' });
    assert.equal(navRef.result.url, 'https://portal.example/reference');
    assert.deepEqual(calls, ['https://portal.example/denied', 'https://portal.example/reference']);
    assert.deepEqual(tabs.get('user').navigations, []);
  } finally {
    globalThis.fetch = original;
  }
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

test('buildTabContext only includes target tab id and HTTP(S) origin; browser_tabs(new) preserves blank foreground tab', async () => {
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
  const ref = { current: null };
  const host = new DesktopHost(tabs, autoApproveBrowserOps(ref), () => {}, () => false, undefined, [], () => true);
  ref.current = host;
  host.register({ runId: 'run-bg-1', chatId: 'chat-bg-1', tabId: 'blank-fg' });

  const s1 = await host.execute('browser.run', { runId: 'run-bg-1', name: 'browser_tabs', args: { action: 'new', url: 'https://docs.example/first' } });
  assert.equal(s1.result.tabId, 'work-1');
  assert.equal(tabs.get('blank-fg').url, 'dv://newtab');

  const s2 = await host.execute('browser.run', { runId: 'run-bg-1', name: 'browser_tabs', args: { action: 'new', url: 'https://docs.example/second' } });
  assert.equal(s2.result.tabId, 'work-2');
});

test('WorkspaceSandbox manifest includes CJK fonts and rejects unsafe package specs', async () => {
  const { WorkspaceSandbox } = await import('../dist/desktop/workspace-exec.js');
  const sandbox = new WorkspaceSandbox(undefined);
  const { commands, name } = sandbox.manifest();
  assert.match(name, /^dv-agent-analysis:dv-agent-analysis-v2-/);
  assert.ok(commands.some(c => c.includes('fonts-noto-cjk')));
  await assert.rejects(
    () => sandbox.execute({
      args: { code: 'print(1)', packages: ['--index-url=https://evil.test/simple'] },
      readInput: async () => Buffer.alloc(0),
      publish: async () => ({}),
      authorize: async () => {},
      signal: new AbortController().signal,
    }),
    /packages 仅允许合法的 PyPI 包名/,
  );
});

test('work environment isolates browser_navigate without hijacking non-navigation tools or explicit tab selection', async () => {
  const tabs = createMockTabs([{ id: 'designer', url: 'http://localhost:8080/platform/designer.html', title: '大屏设计器' }]);
  const seenTargets = [];
  const host = new DesktopHost(tabs, () => {}, () => {}, () => false, undefined, [], () => true);
  host.builtinMcp.register({
    id: 'playwright', name: 'Playwright MCP', version: 'test', status: 'ready',
    connect: async () => {}, listTools: async () => [], release: async () => {}, dispose: async () => {},
    call: async (target, name, callArgs) => {
      seenTargets.push({ name, tabId: target.tabId });
      if (name === 'browser_navigate') await tabs.navigate(target.tabId, callArgs.url);
      return { source: 'official_playwright_mcp', tool: name, tabId: target.tabId, content: [{ type: 'text', text: 'ok' }] };
    },
  });
  host.register({ runId: 'work-eval', chatId: 'chat', tabId: 'designer' });

  // 1. Direct browser_evaluate under environment='work' must execute on initial tab, not spawn an about:blank workTab
  const eval1 = await host.execute('browser.run', {
    runId: 'work-eval',
    environment: 'work',
    name: 'browser_evaluate',
    args: { function: '() => location.href' },
  });
  assert.equal(eval1.tabId, 'designer');
  assert.equal(tabs.createdIds.length, 0);
  assert.deepEqual(seenTargets.at(-1), { name: 'browser_evaluate', tabId: 'designer' });

  // 2. browser_navigate under environment='work' isolates into a hidden workTab
  const nav = await host.execute('browser.run', {
    runId: 'work-eval',
    environment: 'work',
    name: 'browser_navigate',
    args: { url: 'https://docs.example/spec' },
  });
  assert.notEqual(nav.tabId, 'designer');
  assert.equal(tabs.createdIds.length, 1);

  // 3. After explicitly selecting designer tab back, browser_evaluate runs on designer without being hijacked to workTab
  const sel = await host.execute('browser.run', {
    runId: 'work-eval',
    environment: 'work',
    name: 'browser_tabs',
    args: { action: 'select', index: 0 },
  });
  assert.equal(sel.tabId, 'designer');

  const eval2 = await host.execute('browser.run', {
    runId: 'work-eval',
    environment: 'work',
    name: 'browser_evaluate',
    args: { function: '() => document.title' },
  });
  assert.equal(eval2.tabId, 'designer');
  assert.equal(tabs.createdIds.length, 1);
  assert.deepEqual(seenTargets.at(-1), { name: 'browser_evaluate', tabId: 'designer' });
  host.finish('work-eval');
});

test('run-level browser operation auth is required on blank tab in normal mode, skipped in full_access, expires on finish, and honors Retry-After', async () => {
  const tabs = createMockTabs([{ id: 'blank', url: '', title: '新标签页' }]);
  let fullAccess = false;
  const host = new DesktopHost(tabs, () => {}, () => {}, () => false, undefined, [], () => fullAccess);
  let providerCalls = 0;
  host.builtinMcp.register({
    id: 'playwright', name: 'Playwright MCP', version: '0.0.88', status: 'ready',
    connect: async () => {}, listTools: async () => [],
    call: async (target, name, callArgs) => {
      providerCalls++;
      if (name === 'browser_navigate') await tabs.navigate(target.tabId, callArgs.url);
      return { source: 'official_playwright_mcp', tool: name, tabId: target.tabId, content: [{ type: 'text', text: 'ok' }] };
    },
    release: async () => {}, dispose: async () => {},
  });

  // 1. Blank tab in normal mode requires run-level browser-op confirmation; deny returns not_started
  host.register({ runId: 'r-op-1', chatId: 'c-op-1', tabId: 'blank', profileId: 'p1' });
  const deniedNav = host.execute('browser.run', { runId: 'r-op-1', name: 'browser_navigate', args: { url: 'https://docs.example/a' } });
  await new Promise(r => setImmediate(r));
  assert.equal(host.permission?.scope, 'browser-op:navigate');
  assert.equal(host.permission?.critical, false);
  host.answer(host.permission.id, 'deny');
  await assert.rejects(deniedNav, e => e.code === 'BROWSER_OP_AUTH_DENIED' && e.executionStarted === false);
  assert.equal(providerCalls, 0);

  // 2. Approving once grants browser-op for current run only; expires after finish
  const okNav = host.execute('browser.run', { runId: 'r-op-1', name: 'browser_navigate', args: { url: 'https://docs.example/a' } });
  await new Promise(r => setImmediate(r));
  assert.equal(host.permission?.scope, 'browser-op:navigate');
  host.answer(host.permission.id, 'once');
  await new Promise(r => setImmediate(r));
  assert.equal(host.permission?.scope, 'web:https://docs.example');
  host.answer(host.permission.id, 'session');
  await okNav;
  assert.equal(providerCalls, 1);
  // Second navigation in same run reuses run-level grant without re-prompting
  await host.execute('browser.run', { runId: 'r-op-1', name: 'browser_navigate', args: { url: 'https://docs.example/b' } });
  assert.equal(providerCalls, 2);
  host.finish('r-op-1');

  // New run in normal mode requires fresh browser-op confirmation again
  host.register({ runId: 'r-op-2', chatId: 'c-op-1', tabId: 'blank', profileId: 'p1' });
  const secondRunNav = host.execute('browser.run', { runId: 'r-op-2', name: 'browser_navigate', args: { url: 'https://docs.example/c' } });
  await new Promise(r => setImmediate(r));
  assert.equal(host.permission?.scope, 'browser-op:navigate');
  host.answer(host.permission.id, 'deny');
  await assert.rejects(secondRunNav, { code: 'BROWSER_OP_AUTH_DENIED' });

  // 3. In full_access mode, routine browser-op:navigate skips prompting
  fullAccess = true;
  await host.execute('browser.run', { runId: 'r-op-2', name: 'browser_navigate', args: { url: 'https://docs.example/d' } });
  assert.equal(providerCalls, 3);
  assert.equal(host.permission, undefined);

  // 4. Retry-After on 503 blocks immediate retry and is cleared on cancel
  const origFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response('Busy', { status: 503, headers: { 'Retry-After': '30' } });
  try {
    const r503 = await host.execute('browser.run', { runId: 'r-op-2', name: 'web_fetch', args: { url: 'https://api.example/busy' } });
    assert.equal(r503.result.status, 503);
    assert.equal(r503.result.retryAfterMs, 30_000);
    await assert.rejects(
      host.execute('browser.run', { runId: 'r-op-2', name: 'web_fetch', args: { url: 'https://api.example/busy' } }),
      { code: 'WEB_TARGET_RATE_LIMITED' },
    );
  } finally {
    globalThis.fetch = origFetch;
  }
  host.finish('r-op-2');
});

