import test from 'node:test';
import assert from 'node:assert/strict';
import { configureSearchProvider, fetchWeb, htmlToReadableMarkdown, runWebFetch, runWebSearch, unwrapSearchRedirect } from '../dist/desktop/web-tools.js';
import { captureAXSnapshot } from '../dist/desktop/browser-cdp.js';

test('htmlToReadableMarkdown extracts article title, markdown, and table via Readability + Turndown', () => {
  const html = `
    <!doctype html>
    <html>
      <head><title>2025年统计公报 - 国家统计局</title></head>
      <body>
        <nav><a href="/">首页</a><a href="/news">新闻</a></nav>
        <main>
          <article>
            <h1>2025年国民经济和社会发展统计公报</h1>
            <p>全年国内生产总值（GDP）初步核算为 1401879 亿元，比上年增长 5.0%。这是国民经济运行总体平稳的重要体现，三次产业协同发展，结构持续优化。</p>
            <table>
              <thead><tr><th>年份</th><th>GDP（亿元）</th><th>增速</th></tr></thead>
              <tbody><tr><td>2024</td><td>1349084</td><td>5.0%</td></tr><tr><td>2025</td><td>1401879</td><td>5.0%</td></tr></tbody>
            </table>
          </article>
        </main>
        <footer>版权所有</footer>
      </body>
    </html>
  `;
  const res = htmlToReadableMarkdown(html, 'https://www.stats.gov.cn/sj/zxfb/202602/t20260228.html');
  assert.match(res.title, /统计公报/);
  assert.match(res.text, /1401879/);
  assert.match(res.text, /\| 年份 \| GDP（亿元） \| 增速 \|/);
  assert.doesNotMatch(res.text, /版权所有/);
});

test('runWebSearch applies domain filter and falls back across engines when primary returns empty', async () => {
  const seenUrls = [];
  const fakeFetch = async (url) => {
    seenUrls.push(url);
    if (url.includes('bing.com')) {
      return new Response('<html><body>blocked</body></html>', { status: 403, headers: { 'content-type': 'text/html' } });
    }
    if (url.includes('duckduckgo.com')) {
      return new Response(
        '<div class="result"><a class="result__a" href="https://www.stats.gov.cn/2025">2025年统计公报</a><a class="result__snippet">GDP增长5.0%</a></div>',
        { status: 200, headers: { 'content-type': 'text/html' } },
      );
    }
    return new Response('', { status: 404 });
  };

  const res = await runWebSearch(
    { query: '2025年统计公报 GDP', domain: 'stats.gov.cn' },
    async () => {},
    new AbortController().signal,
    fakeFetch,
  );
  assert.equal(res.engine, 'duckduckgo');
  assert.match(res.query, /^site:stats\.gov\.cn /);
  assert.equal(res.results.length, 1);
  assert.equal(res.results[0].url, 'https://www.stats.gov.cn/2025');
  assert.ok(seenUrls.some(u => u.includes('bing.com')));
});

test('captureAXSnapshot builds semantic tree with refs and redacts password fields', async () => {
  let attached = false;
  const fakePage = {
    isDevToolsOpened: () => false,
    debugger: {
      isAttached: () => attached,
      attach: () => { attached = true; },
      detach: () => { attached = false; },
      sendCommand: async (method, params) => {
        if (method === 'Accessibility.enable') return {};
        if (method === 'Accessibility.getFullAXTree') {
          return {
            nodes: [
              { nodeId: '1', role: { value: 'RootWebArea' }, name: { value: '国家数据' }, childIds: ['2', '3', '4'] },
              { nodeId: '2', role: { value: 'heading' }, name: { value: '宏观指标' }, properties: [{ name: 'level', value: { value: 2 } }], childIds: [] },
              { nodeId: '3', role: { value: 'button' }, name: { value: '导出CSV' }, backendDOMNodeId: 101, childIds: [] },
              { nodeId: '4', role: { value: 'textbox' }, name: { value: '密码' }, value: { value: 'secret123' }, backendDOMNodeId: 102, childIds: [] },
            ],
          };
        }
        if (method === 'DOM.getBoxModel' && params?.backendNodeId === 101) {
          return { model: { border: [10, 20, 90, 20, 90, 50, 10, 50] } };
        }
        return {};
      },
    },
  };

  const snap = await captureAXSnapshot(fakePage, new AbortController().signal, { prefix: 'rev1' });
  assert.equal(attached, false);
  assert.equal(snap.elements.length, 2);
  assert.equal(snap.elements[0].ref, 'rev1-ax-1');
  assert.equal(snap.backendNodeIds.get('rev1-ax-1'), 101);
  assert.equal(snap.boxes[0].width, 80);
  assert.match(snap.text, /heading "宏观指标" \[level=2\]/);
  assert.match(snap.text, /button "导出CSV" \[ref=rev1-ax-1\]/);
  assert.doesNotMatch(snap.text, /secret123/);
  assert.match(snap.text, /\[redacted\]/);
});

test('unwrapSearchRedirect decodes DuckDuckGo uddg and protocol-relative links', () => {
  assert.equal(
    unwrapSearchRedirect('//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.stats.gov.cn%2Fsj%2Fzxfb%2F202612.html&rut=abc'),
    'https://www.stats.gov.cn/sj/zxfb/202612.html',
  );
});

test('runWebSearch rejects off-domain Bing results and DuckDuckGo anti-bot placeholder links', async () => {
  const fakeFetch = async (url) => {
    if (url.includes('bing.com')) {
      return new Response(
        '<ol id="b_results"><li class="b_algo"><h2><a href="https://openai.com/">OpenAI | Research</a></h2><p>Generic result</p></li></ol>',
        { status: 200, headers: { 'content-type': 'text/html' } },
      );
    }
    if (url.includes('duckduckgo.com')) {
      return new Response(
        '<html><body>If this persists, click <a href="https://duckduckgo.com/">here</a>.</body></html>',
        { status: 200, headers: { 'content-type': 'text/html' } },
      );
    }
    if (url.includes('baidu.com')) {
      return new Response(
        '<div class="c-container"><h3><a href="https://hai.stanford.edu/ai-index/2026-ai-index-report">2026 AI Index</a></h3><div class="c-abstract">Stanford HAI report</div></div>',
        { status: 200, headers: { 'content-type': 'text/html' } },
      );
    }
    return new Response('', { status: 404 });
  };

  const res = await runWebSearch(
    { query: 'AI Index 2026', domain: 'hai.stanford.edu' },
    async () => {},
    new AbortController().signal,
    fakeFetch,
  );
  assert.equal(res.engine, 'baidu');
  assert.equal(res.results.length, 1);
  assert.equal(res.results[0].url, 'https://hai.stanford.edu/ai-index/2026-ai-index-report');
});

test('runWebFetch extracts portal directory links and flags SPA shells for browser rendering', async () => {
  const dirHtml = `<!doctype html><html><head><title>数据发布</title></head><body><main><ul>${
    Array.from({ length: 6 }, (_, i) => `<li><a href="/sj/zxfb/202612/t_${i}.html">2026年11月第${i + 1}项主要经济指标发布</a></li>`).join('')
  }</ul></main><footer>版权所有</footer></body></html>`;
  const spaHtml = `<!doctype html><html><head><title>Stanford HAI</title></head><body><div id="root"></div><script src="/app.js"></script>${'<!-- pad -->'.repeat(160)}</body></html>`;

  const dirRes = await runWebFetch(
    { url: 'https://www.stats.gov.cn/sj/zxfb/' },
    async () => {},
    new AbortController().signal,
    async () => new Response(dirHtml, { status: 200, headers: { 'content-type': 'text/html' } }),
  );
  assert.match(dirRes.text, /2026年11月第1项主要经济指标发布/);
  assert.match(dirRes.text, /https:\/\/www\.stats\.gov\.cn\/sj\/zxfb\/202612\/t_0\.html/);

  const spaRes = await runWebFetch(
    { url: 'https://hai.stanford.edu/ai-index/2026-ai-index-report' },
    async () => {},
    new AbortController().signal,
    async () => new Response(spaHtml, { status: 200, headers: { 'content-type': 'text/html' } }),
  );
  assert.equal(spaRes.needsBrowserRender, true);
});

test('captureAXSnapshot skips redundant StaticText children already covered by parent heading/link', async () => {
  const fakePage = {
    isDevToolsOpened: () => false,
    debugger: {
      isAttached: () => false,
      attach: () => {},
      detach: () => {},
      sendCommand: async (method) => {
        if (method === 'Accessibility.enable') return {};
        if (method === 'Accessibility.getFullAXTree') {
          return {
            nodes: [
              { nodeId: '1', role: { value: 'RootWebArea' }, name: { value: 'TechCrunch' }, childIds: ['2', '4'] },
              { nodeId: '2', role: { value: 'link' }, name: { value: 'AI Agents Article' }, backendDOMNodeId: 201, childIds: ['3'] },
              { nodeId: '3', role: { value: 'StaticText' }, name: { value: 'AI Agents Article' }, childIds: [] },
              { nodeId: '4', role: { value: 'StaticText' }, name: { value: 'Standalone summary paragraph' }, childIds: [] },
            ],
          };
        }
        return {};
      },
    },
  };
  const snap = await captureAXSnapshot(fakePage, new AbortController().signal, { prefix: 'rev2' });
  assert.match(snap.text, /link "AI Agents Article" \[ref=rev2-ax-1\]/);
  assert.doesNotMatch(snap.text, /StaticText "AI Agents Article"/);
  assert.match(snap.text, /StaticText "Standalone summary paragraph"/);
});

test('runWebSearch routes through Search Provider only when enabled toggle is on', async () => {
  const seenUrls = [];
  const fakeFetch = async (url) => {
    seenUrls.push(String(url));
    if (String(url).startsWith('https://api.tavily.com/search')) {
      return new Response(
        JSON.stringify({
          answer: 'TypeScript leads GitHub in 2026.',
          results: [{ title: 'Octoverse 2026', url: 'https://github.blog/octoverse-2026', content: 'Summary snippet' }],
        }),
        { status: 200, headers: { 'content-type': 'application/json' } },
      );
    }
    return new Response(
      '<ol id="b_results"><li class="b_algo"><h2><a href="https://example.com/fallback">Fallback Result</a></h2><p>Default parser snippet</p></li></ol>',
      { status: 200, headers: { 'content-type': 'text/html' } },
    );
  };
  try {
    configureSearchProvider({ enabled: true, provider: 'tavily', apiKey: 'tvly-test' });
    const enabledRes = await runWebSearch('github 2026', async () => {}, new AbortController().signal, fakeFetch);
    assert.equal(enabledRes.engine, 'tavily');
    assert.equal(enabledRes.answer, 'TypeScript leads GitHub in 2026.');
    assert.equal(enabledRes.results[0].url, 'https://github.blog/octoverse-2026');

    configureSearchProvider({ enabled: false, provider: 'tavily', apiKey: 'tvly-test' });
    const disabledRes = await runWebSearch('github 2026', async () => {}, new AbortController().signal, fakeFetch);
    assert.notEqual(disabledRes.engine, 'tavily');
    assert.equal(disabledRes.results[0].url, 'https://example.com/fallback');
    assert.equal(seenUrls.filter((u) => u.startsWith('https://api.tavily.com')).length, 1);
  } finally {
    configureSearchProvider(null);
  }
});

test('runWebFetch supports offset pagination, totalChars, and jsonFields projection', async () => {
  const longText = 'A'.repeat(600) + 'B'.repeat(400);
  const textFetch = async () =>
    new Response(longText, { status: 200, headers: { 'content-type': 'text/plain' } });

  const page1 = await runWebFetch(
    { url: 'https://example.com/long.txt', maxChars: 600, offset: 0 },
    async () => {},
    new AbortController().signal,
    textFetch,
  );
  assert.equal(page1.totalChars, 1000);
  assert.equal(page1.offset, 0);
  assert.equal(page1.truncated, true);
  assert.equal(page1.text, 'A'.repeat(600));

  const page2 = await runWebFetch(
    { url: 'https://example.com/long.txt', maxChars: 600, offset: 600 },
    async () => {},
    new AbortController().signal,
    textFetch,
  );
  assert.equal(page2.totalChars, 1000);
  assert.equal(page2.offset, 600);
  assert.equal(page2.truncated, false);
  assert.equal(page2.text, 'B'.repeat(400));

  const jsonFetch = async () =>
    new Response(
      JSON.stringify({
        total_count: 42,
        incomplete_results: false,
        items: [{ full_name: 'a/b', stargazers_count: 100, owner: { avatar_url: 'https://x' } }],
      }),
      { status: 200, headers: { 'content-type': 'application/json' } },
    );
  const jsonRes = await runWebFetch(
    { url: 'https://api.github.com/search/repositories', jsonFields: ['total_count', 'items.full_name'] },
    async () => {},
    new AbortController().signal,
    jsonFetch,
  );
  const parsed = JSON.parse(jsonRes.text);
  assert.deepEqual(parsed, { total_count: 42, items: [{ full_name: 'a/b' }] });

  assert.throws(
    () => fetchWeb({ urls: ['https://example.com/a', 'https://example.com/b'], offset: 10 }, async () => {}, new AbortController().signal, textFetch),
    /批量模式不支持 offset/,
  );
});
