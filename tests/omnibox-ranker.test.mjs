import assert from 'node:assert/strict';
import test from 'node:test';
import {
  extractSearchQueryFromUrl,
  normalizeOmniboxUrl,
  rankOmniboxSuggestions,
} from '../dist/desktop/omnibox-ranker.js';

test('normalizeOmniboxUrl treats http/https, www., #hash, and trailing slash as the same page', () => {
  assert.equal(normalizeOmniboxUrl('http://www.Example.com/'), normalizeOmniboxUrl('https://example.com'));
  assert.equal(normalizeOmniboxUrl('https://www.github.com/openai/repo/#readme'), normalizeOmniboxUrl('http://github.com/openai/repo'));
  assert.notEqual(normalizeOmniboxUrl('https://example.com/a'), normalizeOmniboxUrl('https://example.com/b'));
});

test('extractSearchQueryFromUrl extracts queries from search result URLs', () => {
  assert.equal(extractSearchQueryFromUrl('https://www.bing.com/search?q=Gemini+AI'), 'gemini ai');
  assert.equal(extractSearchQueryFromUrl('https://www.baidu.com/s?wd=%E5%A4%A9%E6%B0%94'), '天气');
  assert.equal(extractSearchQueryFromUrl('https://github.com/'), '');
});

test('rankOmniboxSuggestions caps empty focus to 8 frequent items and deduplicates across sources', () => {
  const now = Date.now();
  const items = rankOmniboxSuggestions({
    query: '',
    now,
    openTabs: [
      { id: 't1', title: 'GitHub', url: 'https://www.github.com/' },
    ],
    bookmarks: [
      { title: 'GitHub Bookmark', url: 'http://github.com', createdAt: now - 1000 },
      { title: 'Docs', url: 'https://docs.example.com', createdAt: now - 2000 },
    ],
    searchHistory: [
      { id: 'sh-1', query: 'gemini', count: 5, searchedAt: now - 1000 },
      { id: 'sh-2', query: 'electron', count: 2, searchedAt: now - 2000 },
    ],
    history: [
      { title: 'gemini - Bing', url: 'https://www.bing.com/search?q=gemini', visitCount: 4, typedCount: 0, visitedAt: now - 500 },
      { id: 'h-gh', title: 'GitHub', url: 'https://github.com/', visitCount: 10, typedCount: 3, visitedAt: now - 1000 },
      ...Array.from({ length: 12 }, (_, i) => ({
        title: `Site ${i}`,
        url: `https://site${i}.example.com/`,
        visitCount: 1,
        typedCount: 0,
        visitedAt: now - (i + 10) * 60_000,
      })),
    ],
  });

  assert.equal(items.length, 8);
  // 'gemini' search + bing.com/search?q=gemini must only appear once
  assert.equal(items.filter((i) => i.title.toLowerCase().includes('gemini')).length, 1);
  // http://github.com and https://github.com/ must only appear once
  assert.equal(items.filter((i) => i.url.includes('github.com')).length, 1);
  // High-frecency GitHub should rank ahead of 1-visit sites and preserve recordId for removal
  const gh = items.find((i) => i.url.includes('github.com'));
  assert.equal(gh?.recordId, 'h-gh');
  assert.equal(items.find((i) => i.kind === 'search' && i.query === 'gemini')?.recordId, 'sh-1');
  assert.ok(items.findIndex((i) => i.url.includes('github.com')) < items.findIndex((i) => i.url.includes('site0')));
});

test('rankOmniboxSuggestions supports multi-token and fuzzy subsequence matching without duplicates', () => {
  const now = Date.now();
  const multi = rankOmniboxSuggestions({
    query: 'gh repo',
    now,
    direct: { kind: 'search-direct', query: 'gh repo', title: 'gh repo', url: '使用 Bing 搜索' },
    history: [
      { title: 'gh - my-repo overview', url: 'https://github.com/user/my-repo', visitCount: 3, typedCount: 1, visitedAt: now },
      { title: 'Unrelated Page', url: 'https://news.ycombinator.com', visitCount: 20, typedCount: 5, visitedAt: now },
    ],
  });
  assert.equal(multi.length, 2);
  assert.equal(multi[1].url, 'https://github.com/user/my-repo');

  const fuzzy = rankOmniboxSuggestions({
    query: 'gthb',
    now,
    direct: { kind: 'search-direct', query: 'gthb', title: 'gthb', url: '使用 Bing 搜索' },
    history: [
      { title: 'GitHub', url: 'https://www.github.com', visitCount: 5, typedCount: 2, visitedAt: now },
    ],
  });
  assert.equal(fuzzy.length, 2);
  assert.equal(fuzzy[1].url, 'https://www.github.com');
});

test('rankOmniboxSuggestions prioritizes exact match over high-frequency prefix/contains matches', () => {
  const now = 1_700_000_000_000;
  const ranked = rankOmniboxSuggestions({
    query: 'stats',
    now,
    bookmarks: [
      { title: 'stats', url: 'https://www.stats.gov.cn/', createdAt: now - 86_400_000 * 30 },
    ],
    history: [
      { id: 'h1', title: 'stats dashboard daily', url: 'https://example.com/stats-daily', visitCount: 500, typedCount: 50, visitedAt: now },
    ],
  });
  assert.equal(ranked[0].kind, 'bookmark');
  assert.equal(ranked[0].title, 'stats');
});
