import test from 'node:test';
import assert from 'node:assert/strict';
import { configureSearchProvider, fetchWeb, htmlToReadableMarkdown, runWebFetch, runWebSearch, unwrapSearchRedirect } from '../dist/desktop/web-tools.js';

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

test('classifyHttpResponse and classifyNetworkError classify 1xx-5xx, Retry-After, and network/policy errors', async () => {
  const { classifyHttpResponse, classifyNetworkError, parseRetryAfterMs } = await import('../dist/desktop/web-tools.js');

  assert.equal(classifyHttpResponse(102).requestStatus, 'succeeded');
  assert.equal(classifyHttpResponse(200).contentStatus, 'usable');
  assert.equal(classifyHttpResponse(302).requestStatus, 'http_error');

  const forbidden = classifyHttpResponse(403);
  assert.equal(forbidden.contentStatus, 'blocked');
  assert.equal(forbidden.retryable, false);
  assert.equal(forbidden.recovery.nextAction, 'use_authorized_source');

  const notFound = classifyHttpResponse(404);
  assert.equal(notFound.retryable, false);
  assert.equal(notFound.recovery.nextAction, 'adjust_query');

  const rateLimited = classifyHttpResponse(429, new Headers({ 'Retry-After': '15' }));
  assert.equal(rateLimited.contentStatus, 'rate_limited');
  assert.equal(rateLimited.retryable, true);
  assert.equal(rateLimited.retryAfterMs, 15_000);

  const futureDate = new Date(Date.now() + 20_000).toUTCString();
  const parsedDateMs = parseRetryAfterMs(new Headers({ 'Retry-After': futureDate }));
  assert.ok(typeof parsedDateMs === 'number' && parsedDateMs >= 10_000 && parsedDateMs <= 25_000);

  const unavailable = classifyHttpResponse(503, new Headers({ 'Retry-After': '10' }));
  assert.equal(unavailable.retryable, true);
  assert.equal(unavailable.retryAfterMs, 10_000);

  assert.equal(classifyNetworkError(Object.assign(new Error('timed out'), { code: 'WEB_TIMEOUT' })).requestStatus, 'timeout');
  assert.equal(classifyNetworkError(Object.assign(new Error('getaddrinfo ENOTFOUND'), { code: 'ENOTFOUND' })).requestStatus, 'dns_error');
  assert.equal(classifyNetworkError(Object.assign(new Error('aborted'), { name: 'AbortError' })).requestStatus, 'cancelled');
  const blocked = classifyNetworkError(Object.assign(new Error('blocked'), { code: 'WEB_TARGET_BLOCKED' }));
  assert.equal(blocked.requestStatus, 'blocked_by_policy');
  assert.equal(blocked.executed, false);
});

test('runWebSearch failures return structured status without suggesting browser_navigate', async () => {
  const { runWebSearch, configureSearchProvider } = await import('../dist/desktop/web-tools.js');
  configureSearchProvider(null);
  const res = await runWebSearch(
    { query: '国家统计局月度数据' },
    async () => {},
    new AbortController().signal,
    async () => new Response('Rate limited', { status: 429, headers: { 'Retry-After': '5' } }),
  );
  assert.equal(res.httpStatus, 429);
  assert.equal(res.contentStatus, 'rate_limited');
  assert.equal(res.retryable, true);
  assert.equal(res.retryAfterMs, 5_000);
  assert.equal(res.executed, true);
  assert.doesNotMatch(res.note || '', /browser_navigate|browser_snapshot/);
});

test('htmlToReadableText prunes hidden mobile containers and deduplicates repeated responsive article bodies', async () => {
  const { htmlToReadableText, htmlToReadableMarkdown } = await import('../dist/desktop/web-extract.js');
  const bodyParagraphs = `
    <p>2026年11月份，全国规模以上工业增加值同比实际增长4.6%，环比增长0.31%。分三大门类看，采矿业增加值同比增长0.3%，制造业增长4.8%，电力热力燃气及水生产和供应业增长7.3%。</p>
    <p>1—11月份，全国固定资产投资（不含农户）395107亿元，同比下降8.9%；其中高技术产业投资同比增长3.6%，信息服务业投资增长19.9%。</p>
    <p>11月份，社会消费品零售总额44096亿元，同比增长0.5%。其中除汽车以外的消费品零售额40625亿元，同比增长2.8%。</p>
  `;
  const htmlWithCssHidden = `<!doctype html><html><head><title>统计发布</title>
    <style>
      .wap-only { display: none; }
      @media (max-width: 768px) { .pc-only { display: none; } }
    </style>
  </head><body>
    <article>
      <div class="pc-only">${bodyParagraphs}</div>
      <div class="wap-only">${bodyParagraphs}</div>
    </article>
  </body></html>`;
  const extractedCss = htmlToReadableText(htmlWithCssHidden, 'https://www.stats.gov.cn/sj/zxfb/demo.html');
  assert.equal((extractedCss.text.match(/全国规模以上工业增加值同比实际增长4\.6%/g) || []).length, 1);

  const htmlWithUnstyledDup = `<!doctype html><html><head><title>统计发布</title></head><body>
    <article>
      <section>${bodyParagraphs}</section>
      <section>${bodyParagraphs}</section>
    </article>
  </body></html>`;
  const extractedDup = htmlToReadableMarkdown(htmlWithUnstyledDup, 'https://www.stats.gov.cn/sj/zxfb/demo2.html');
  assert.equal((extractedDup.text.match(/全国规模以上工业增加值同比实际增长4\.6%/g) || []).length, 1);
});

test('runWebFetch caches 200 responses for pagination and bypasses cache on refresh', async () => {
  let fetchCalls = 0;
  const longText = 'A'.repeat(1200) + 'B'.repeat(1200);
  const fakeFetch = async () => {
    fetchCalls += 1;
    return new Response(longText, { status: 200, headers: { 'content-type': 'text/plain; charset=utf-8' } });
  };
  const authorize = async () => {};
  const controller = new AbortController();

  const p1 = await runWebFetch({ url: 'https://arxiv.org/html/cache-demo', maxChars: 1000, offset: 0 }, authorize, controller.signal, fakeFetch);
  assert.equal(fetchCalls, 1);
  assert.equal(p1.truncated, true);
  assert.equal(p1.text.length, 1000);

  const p2 = await runWebFetch({ url: 'https://arxiv.org/html/cache-demo', maxChars: 1000, offset: 1200 }, authorize, controller.signal, fakeFetch);
  assert.equal(fetchCalls, 1);
  assert.equal(p2.offset, 1200);
  assert.ok(p2.text.startsWith('BBB'));

  await runWebFetch({ url: 'https://arxiv.org/html/cache-demo', maxChars: 1000, offset: 0, refresh: true }, authorize, controller.signal, fakeFetch);
  assert.equal(fetchCalls, 2);
});

test('extractWebPageMarkdown uses Defuddle to preserve MDN intro, properties table, and code blocks', async () => {
  const { extractWebPageMarkdown } = await import('../dist/desktop/web-extract.js');
  const mdnHtml = `<!doctype html><html><head><title>GET request method - HTTP | MDN</title></head><body>
    <header><nav>References &gt; HTTP &gt; Request methods</nav></header>
    <main><article class="main-page-content">
      <h1>GET</h1>
      <section class="content-section">
        <p>The HTTP <strong>GET</strong> method requests a representation of the specified resource. Requests using GET should only be used to request data.</p>
        <table class="properties"><tbody>
          <tr><th>Request has body</th><td>No</td></tr>
          <tr><th>Successful response has body</th><td>Yes</td></tr>
          <tr><th>Safe</th><td>Yes</td></tr>
          <tr><th>Idempotent</th><td>Yes</td></tr>
          <tr><th>Cacheable</th><td>Yes</td></tr>
        </tbody></table>
      </section>
      <section>
        <h2>Syntax</h2>
        <pre><code>GET /contact HTTP/1.1</code></pre>
      </section>
    </article></main>
  </body></html>`;
  const extracted = await extractWebPageMarkdown(mdnHtml, 'https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Methods/GET');
  assert.match(extracted.text, /requests a representation of the specified resource/);
  assert.match(extracted.text, /Safe\s*\|\s*Yes/);
  assert.match(extracted.text, /Idempotent\s*\|\s*Yes/);
  assert.match(extracted.text, /Cacheable\s*\|\s*Yes/);
  assert.match(extracted.text, /GET \/contact HTTP\/1\.1/);
});
