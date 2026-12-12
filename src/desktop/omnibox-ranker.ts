export interface OmniboxSuggestionItem {
  kind: 'navigate' | 'search-direct' | 'tab' | 'bookmark' | 'search' | 'history';
  title: string;
  url: string;
  query?: string;
  tabId?: string;
  recordId?: string;
}

export interface OmniboxRankInput {
  query: string;
  direct?: OmniboxSuggestionItem | null;
  openTabs?: Array<{ id: string; title?: string; url?: string }>;
  searchHistory?: Array<{ id?: string; query?: string; count?: number; searchedAt?: number }>;
  bookmarks?: Array<{ title?: string; url?: string; createdAt?: number }>;
  history?: Array<{ id?: string; title?: string; url?: string; visitCount?: number; typedCount?: number; visitedAt?: number }>;
  maxItems?: number;
  now?: number;
}

/** Normalizes a URL for Chrome-style deduplication (ignores http/https, leading www., #hash, and trailing slash). */
export function normalizeOmniboxUrl(rawUrl: string): string {
  const trimmed = String(rawUrl ?? '').trim();
  if (!trimmed) return '';
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
      return parsed.href.toLowerCase();
    }
    let host = parsed.hostname.toLowerCase();
    if (host.startsWith('www.')) host = host.slice(4);
    const port = parsed.port ? `:${parsed.port}` : '';
    let pathname = parsed.pathname || '/';
    if (pathname.length > 1 && pathname.endsWith('/')) pathname = pathname.slice(0, -1);
    return `${host}${port}${pathname}${parsed.search}`;
  } catch {
    return trimmed.toLowerCase();
  }
}

/** Extracts the search query from common search engine result URLs to avoid duplicating search history. */
export function extractSearchQueryFromUrl(rawUrl: string): string {
  const trimmed = String(rawUrl ?? '').trim();
  if (!trimmed) return '';
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return '';
    const host = parsed.hostname.toLowerCase().replace(/^www\./, '');
    const path = parsed.pathname.toLowerCase();
    if (host === 'bing.com' || host.endsWith('.bing.com')) {
      if (path.startsWith('/search')) return (parsed.searchParams.get('q') ?? '').trim().toLowerCase();
    } else if (host === 'google.com' || host.startsWith('google.')) {
      if (path.startsWith('/search')) return (parsed.searchParams.get('q') ?? '').trim().toLowerCase();
    } else if (host === 'baidu.com' || host.endsWith('.baidu.com')) {
      if (path === '/s' || path.startsWith('/s/')) return (parsed.searchParams.get('wd') ?? parsed.searchParams.get('word') ?? '').trim().toLowerCase();
    } else if (host === 'duckduckgo.com' || host.endsWith('.duckduckgo.com')) {
      const q = (parsed.searchParams.get('q') ?? '').trim().toLowerCase();
      if (q) return q;
    }
  } catch {}
  return '';
}

function isSubsequence(needle: string, haystack: string): boolean {
  if (!needle) return false;
  let i = 0;
  for (let j = 0; j < haystack.length && i < needle.length; j++) {
    if (haystack[j] === needle[i]) i++;
  }
  return i === needle.length;
}

function matchScore(query: string, title: string, urlOrHost: string): number {
  const q = query.trim().toLowerCase();
  if (!q) return 1;
  const t = title.toLowerCase();
  const u = urlOrHost.toLowerCase();
  const normalizedUrl = normalizeOmniboxUrl(urlOrHost);

  if (t === q || normalizedUrl === q || u === q) return 2000;
  if (t.startsWith(q) || normalizedUrl.startsWith(q) || u.startsWith(q)) return 1000;
  if (t.includes(q) || normalizedUrl.includes(q) || u.includes(q)) return 600;

  const tokens = q.split(/\s+/).filter(Boolean);
  if (tokens.length > 1) {
    const combined = `${t} ${normalizedUrl}`;
    if (tokens.every((tok) => combined.includes(tok))) return 350;
  }

  const compactQ = q.replace(/\s+/g, '');
  if (compactQ.length >= 2) {
    const compactTarget = `${normalizedUrl} ${t}`.replace(/\s+/g, '');
    if (isSubsequence(compactQ, compactTarget)) return 150;
  }
  return 0;
}

function recencyBonus(ts: number | undefined, nowTs: number): number {
  if (!ts || !Number.isFinite(ts)) return 0;
  const ageHours = Math.max(0, (nowTs - ts) / 3_600_000);
  if (ageHours < 1) return 60;
  if (ageHours < 24) return 40;
  if (ageHours < 24 * 7) return 20;
  return 5;
}

/** Ranks and deduplicates omnibox suggestions to match Chrome's compact, frecency-first behavior. */
export function rankOmniboxSuggestions(input: OmniboxRankInput): OmniboxSuggestionItem[] {
  const maxItems = Math.max(1, input.maxItems ?? 8);
  const nowTs = input.now ?? Date.now();
  const q = String(input.query ?? '').trim();
  const result: OmniboxSuggestionItem[] = [];
  const seenUrls = new Set<string>();
  const seenQueries = new Set<string>();

  const registerItem = (item: OmniboxSuggestionItem): boolean => {
    if (item.kind === 'search' || item.kind === 'search-direct') {
      const qKey = String(item.query ?? item.title ?? '').trim().toLowerCase();
      if (!qKey || seenQueries.has(qKey)) return false;
      seenQueries.add(qKey);
      return true;
    }
    const urlKey = normalizeOmniboxUrl(item.url);
    if (!urlKey || seenUrls.has(urlKey)) return false;
    const searchQ = extractSearchQueryFromUrl(item.url);
    if (searchQ && seenQueries.has(searchQ)) return false;
    seenUrls.add(urlKey);
    if (searchQ) seenQueries.add(searchQ);
    return true;
  };

  if (q && input.direct) {
    if (registerItem(input.direct)) result.push(input.direct);
  }

  const candidates: Array<{ item: OmniboxSuggestionItem; tier: number; score: number }> = [];

  for (const s of input.searchHistory ?? []) {
    const sq = String(s.query ?? '').trim();
    if (!sq) continue;
    const ms = q ? matchScore(q, sq, sq) : 1;
    if (q && ms === 0) continue;
    const frecency = Math.log1p((s.count ?? 1) * 3) * 35 + recencyBonus(s.searchedAt, nowTs);
    candidates.push({
      item: { kind: 'search', query: sq, title: sq, url: sq, ...(s.id ? { recordId: String(s.id) } : {}) },
      tier: q ? ms : 0,
      score: frecency + 15,
    });
  }

  for (const t of input.openTabs ?? []) {
    if (!t.url) continue;
    const title = String(t.title ?? t.url);
    const ms = q ? matchScore(q, title, t.url) : 1;
    if (q && ms === 0) continue;
    if (!q) continue; // Chrome zero-suggest prioritizes frequent history/searches over listing open tabs.
    candidates.push({
      item: { kind: 'tab', tabId: t.id, title, url: t.url },
      tier: ms,
      score: 120,
    });
  }

  for (const b of input.bookmarks ?? []) {
    if (!b.url) continue;
    const title = String(b.title ?? b.url);
    const ms = q ? matchScore(q, title, b.url) : 1;
    if (q && ms === 0) continue;
    candidates.push({
      item: { kind: 'bookmark', title, url: b.url },
      tier: q ? ms : 0,
      score: 45 + recencyBonus(b.createdAt, nowTs),
    });
  }

  for (const h of input.history ?? []) {
    if (!h.url) continue;
    const title = String(h.title ?? h.url);
    const ms = q ? matchScore(q, title, h.url) : 1;
    if (q && ms === 0) continue;
    const typed = Number(h.typedCount ?? 0);
    const visits = Number(h.visitCount ?? 1);
    const frecency = Math.log1p(typed * 4 + visits) * 40 + recencyBonus(h.visitedAt, nowTs);
    candidates.push({
      item: { kind: 'history', title, url: h.url, ...(h.id ? { recordId: String(h.id) } : {}) },
      tier: q ? ms : 0,
      score: frecency + (typed > 0 ? 30 : 0),
    });
  }

  candidates.sort((a, b) => (b.tier - a.tier) || (b.score - a.score));

  for (const { item } of candidates) {
    if (result.length >= maxItems) break;
    if (registerItem(item)) result.push(item);
  }

  // Fallback for empty focus when profile has few history/search records: include open tabs up to maxItems.
  if (!q && result.length < maxItems) {
    for (const t of input.openTabs ?? []) {
      if (result.length >= maxItems) break;
      if (!t.url) continue;
      const item: OmniboxSuggestionItem = { kind: 'tab', tabId: t.id, title: String(t.title ?? t.url), url: t.url };
      if (registerItem(item)) result.push(item);
    }
  }

  return result;
}
