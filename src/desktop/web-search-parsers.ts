import { decodeHtmlEntities, stripHtmlTags } from './web-extract.js';

export interface WebSearchResultItem {
  title: string;
  url: string;
  snippet: string;
}

const DEFAULT_SEARCH_LIMIT = 10;
const SEARCH_ENGINE_HOSTS = ['bing.com', 'duckduckgo.com', 'baidu.com', 'google.com', 'so.com', 'sogou.com'];

export function unwrapSearchRedirect(rawUrl: string): string {
  const normalized = rawUrl.startsWith('//') ? `https:${rawUrl}` : rawUrl;
  try {
    const parsed = new URL(normalized);
    if (parsed.hostname.endsWith('bing.com') && parsed.pathname === '/ck/a') {
      const u = parsed.searchParams.get('u');
      if (u && u.startsWith('a1')) {
        const b64 = u.slice(2).replace(/-/g, '+').replace(/_/g, '/');
        const decoded = Buffer.from(b64, 'base64').toString('utf8');
        if (/^https?:\/\//i.test(decoded)) return decoded;
      }
    }
    if (parsed.hostname.endsWith('duckduckgo.com') && parsed.pathname.startsWith('/l/')) {
      const uddg = parsed.searchParams.get('uddg');
      if (uddg && /^https?:\/\//i.test(uddg)) return uddg;
    }
  } catch {
    // Keep normalized URL on parse failure
  }
  return normalized;
}

function isSearchEngineUrl(rawUrl: string): boolean {
  try {
    const host = new URL(rawUrl).hostname.toLowerCase();
    return SEARCH_ENGINE_HOSTS.some((d) => host === d || host.endsWith(`.${d}`));
  } catch {
    return false;
  }
}

export function extractTargetDomain(domain?: string, query?: string): string {
  const clean = typeof domain === 'string'
    ? domain.trim().replace(/^https?:\/\//i, '').replace(/\/.*$/, '').toLowerCase()
    : '';
  if (clean) return clean;
  const siteMatch = typeof query === 'string' ? query.match(/(?:^|\s)site:([a-z0-9.-]+\.[a-z]{2,})(?:\s|$)/i) : null;
  return siteMatch ? siteMatch[1].toLowerCase() : '';
}

export function matchesSearchDomain(rawUrl: string, targetDomain: string): boolean {
  if (!targetDomain) return true;
  try {
    const host = new URL(rawUrl).hostname.toLowerCase();
    return host === targetDomain || host.endsWith(`.${targetDomain}`);
  } catch {
    return false;
  }
}

export function filterSearchResults(
  items: WebSearchResultItem[],
  domain?: string,
  query?: string,
): WebSearchResultItem[] {
  const cleaned = items.filter((item) => {
    if (!item.url || !item.title) return false;
    if (isSearchEngineUrl(item.url)) return false;
    if (/^(?:here|continue|next|more)$/i.test(item.title.trim())) return false;
    return true;
  });
  const targetDomain = extractTargetDomain(domain, query);
  if (!targetDomain) return cleaned;
  return cleaned.filter((item) => matchesSearchDomain(item.url, targetDomain));
}

export function parseDuckDuckGoResults(html: string, limit = DEFAULT_SEARCH_LIMIT): WebSearchResultItem[] {
  const items: WebSearchResultItem[] = [];
  const seen = new Set<string>();
  const blocks = html.split(/<div\b[^>]*class="[^"]*\bresult\b[^"]*"[^>]*>/i).slice(1);
  for (const block of blocks) {
    const linkMatch = block.match(/<a\b[^>]*class="[^"]*\bresult__a\b[^"]*"[^>]*href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/i);
    if (!linkMatch) continue;
    const url = unwrapSearchRedirect(decodeHtmlEntities(linkMatch[1]).trim());
    if (!/^https?:\/\//i.test(url) || isSearchEngineUrl(url) || seen.has(url)) continue;
    const title = stripHtmlTags(linkMatch[2]);
    if (!title) continue;
    const snippetMatch = block.match(/<a\b[^>]*class="[^"]*\bresult__snippet\b[^"]*"[^>]*>([\s\S]*?)<\/a>/i)
      || block.match(/<div\b[^>]*class="[^"]*\bresult__snippet\b[^"]*"[^>]*>([\s\S]*?)<\/div>/i);
    seen.add(url);
    items.push({ title, url, snippet: snippetMatch ? stripHtmlTags(snippetMatch[1]) : '' });
    if (items.length >= limit) break;
  }
  return items;
}

export function parseBaiduSearchResults(html: string, limit = DEFAULT_SEARCH_LIMIT): WebSearchResultItem[] {
  const items: WebSearchResultItem[] = [];
  const seen = new Set<string>();
  const blocks = html.split(/<div\b[^>]*class="[^"]*\bc-container\b[^"]*"[^>]*>/i).slice(1);
  for (const block of blocks) {
    const linkMatch = block.match(/<h3[^>]*>[\s\S]*?<a\b[^>]*href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/i);
    if (!linkMatch) continue;
    const url = decodeHtmlEntities(linkMatch[1]).trim();
    if (!/^https?:\/\//i.test(url) || seen.has(url)) continue;
    const title = stripHtmlTags(linkMatch[2]);
    if (!title) continue;
    const snippetMatch = block.match(/<span\b[^>]*class="[^"]*\bcontent-right_[^"]*"[^>]*>([\s\S]*?)<\/span>/i)
      || block.match(/<div\b[^>]*class="[^"]*\bc-abstract\b[^"]*"[^>]*>([\s\S]*?)<\/div>/i);
    seen.add(url);
    items.push({ title, url, snippet: snippetMatch ? stripHtmlTags(snippetMatch[1]) : '' });
    if (items.length >= limit) break;
  }
  return items;
}

export function parseBingSearchResults(html: string, limit = DEFAULT_SEARCH_LIMIT): WebSearchResultItem[] {
  const items: WebSearchResultItem[] = [];
  const seen = new Set<string>();
  const blocks = html.split(/<li\b[^>]*class="[^"]*\bb_algo\b[^"]*"[^>]*>/i).slice(1);

  for (const block of blocks) {
    const endIdx = block.search(/<\/li>\s*(?:<li\b|<\/ol>)/i);
    const segment = endIdx >= 0 ? block.slice(0, endIdx) : block.slice(0, 6000);
    const linkMatch = segment.match(/<h2[^>]*>[\s\S]*?<a\b[^>]*href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/i);
    if (!linkMatch) continue;

    const rawHref = decodeHtmlEntities(linkMatch[1]).trim();
    const url = unwrapSearchRedirect(rawHref);
    if (!/^https?:\/\//i.test(url) || isSearchEngineUrl(url) || seen.has(url)) continue;
    const title = stripHtmlTags(linkMatch[2]);
    if (!title) continue;

    const snippetMatch =
      segment.match(/<div\b[^>]*class="[^"]*\bb_caption\b[^"]*"[^>]*>[\s\S]*?<p[^>]*>([\s\S]*?)<\/p>/i) ||
      segment.match(/<p\b[^>]*class="[^"]*\bb_lineclamp\d*\b[^"]*"[^>]*>([\s\S]*?)<\/p>/i) ||
      segment.match(/<p[^>]*>([\s\S]*?)<\/p>/i);
    const snippet = snippetMatch ? stripHtmlTags(snippetMatch[1]) : '';

    seen.add(url);
    items.push({ title, url, snippet });
    if (items.length >= limit) break;
  }

  return items;
}

export function parseGenericSearchLinks(html: string, baseUrl: string, limit = DEFAULT_SEARCH_LIMIT): WebSearchResultItem[] {
  const items: WebSearchResultItem[] = [];
  const seen = new Set<string>();
  const baseOrigin = new URL(baseUrl).origin;
  const anchorRegex = /<a\b[^>]*href="([^"]+)"[^>]*>([\s\S]*?)<\/a>/gi;
  let match: RegExpExecArray | null;
  while ((match = anchorRegex.exec(html)) !== null) {
    const rawHref = decodeHtmlEntities(match[1]).trim();
    if (!rawHref || rawHref.startsWith('#') || rawHref.startsWith('javascript:')) continue;
    let resolved: string;
    try {
      resolved = unwrapSearchRedirect(new URL(rawHref, baseUrl).href);
    } catch {
      continue;
    }
    if (!/^https?:\/\//i.test(resolved) || isSearchEngineUrl(resolved)) continue;
    try {
      if (new URL(resolved).origin === baseOrigin) continue;
    } catch {
      continue;
    }
    const title = stripHtmlTags(match[2]);
    if (title.length < 4 || seen.has(resolved)) continue;
    seen.add(resolved);
    items.push({ title, url: resolved, snippet: '' });
    if (items.length >= limit) break;
  }
  return items;
}
