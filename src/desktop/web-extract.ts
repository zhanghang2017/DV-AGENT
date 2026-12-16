import { Readability } from '@mozilla/readability';
import { parseHTML } from 'linkedom';
import TurndownService from 'turndown';

const NAMED_ENTITIES: Record<string, string> = {
  amp: '&',
  lt: '<',
  gt: '>',
  quot: '"',
  apos: "'",
  nbsp: ' ',
  ndash: '–',
  mdash: '—',
  hellip: '…',
  copy: '©',
  reg: '®',
};

export function decodeHtmlEntities(input: string): string {
  return input.replace(/&(#x[0-9a-fA-F]+|#\d+|[a-zA-Z]+);/g, (full, entity: string) => {
    if (entity.startsWith('#x') || entity.startsWith('#X')) {
      const code = Number.parseInt(entity.slice(2), 16);
      return Number.isFinite(code) && code > 0 ? String.fromCodePoint(code) : full;
    }
    if (entity.startsWith('#')) {
      const code = Number.parseInt(entity.slice(1), 10);
      return Number.isFinite(code) && code > 0 ? String.fromCodePoint(code) : full;
    }
    return NAMED_ENTITIES[entity] ?? full;
  });
}

export function stripHtmlTags(html: string): string {
  return decodeHtmlEntities(html.replace(/<[^>]+>/g, ' '))
    .replace(/\s+/g, ' ')
    .trim();
}

function stripHtmlFallback(html: string): { title: string; text: string } {
  const titleMatch = html.match(/<title[^>]*>([\s\S]*?)<\/title>/i);
  const title = titleMatch ? stripHtmlTags(titleMatch[1]) : '';

  const cleaned = html
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/<(script|style|noscript|svg|template|head)\b[^>]*>[\s\S]*?<\/\1>/gi, ' ')
    .replace(/<br\s*\/?>/gi, '\n')
    .replace(/<\/(p|div|section|article|main|aside|header|footer|li|tr|h[1-6]|blockquote|pre)>/gi, '\n')
    .replace(/<(li|tr|h[1-6]|p|div)\b[^>]*>/gi, '\n')
    .replace(/<[^>]+>/g, ' ');

  const decoded = decodeHtmlEntities(cleaned);
  const lines = decoded
    .split(/\r?\n/)
    .map((line) => line.replace(/[ \t\f\v\u00a0]+/g, ' ').trim())
    .filter(Boolean);

  return { title, text: lines.join('\n') };
}

function createTurndown(): TurndownService {
  const td = new TurndownService({ headingStyle: 'atx', codeBlockStyle: 'fenced', bulletListMarker: '-' });
  td.remove(['script', 'style', 'noscript', 'template']);
  td.addRule('stripSvg', { filter: (node) => node.nodeName === 'SVG', replacement: () => '' });
  td.addRule('tableCell', {
    filter: ['th', 'td'],
    replacement: (content) => ` ${content.replace(/\s+/g, ' ').trim()} |`,
  });
  td.addRule('tableRow', {
    filter: 'tr',
    replacement: (content, node) => {
      const trimmed = content.trim();
      if (!trimmed) return '';
      const row = `| ${trimmed}\n`;
      const parent = (node as any)?.parentNode;
      const isHead = parent?.nodeName === 'THEAD' || (!(node as any)?.previousElementSibling && (node as any)?.querySelector?.('th'));
      if (isHead) {
        const cols = Math.max(1, (trimmed.match(/\|/g) || []).length);
        return row + `|${' --- |'.repeat(cols)}\n`;
      }
      return row;
    },
  });
  td.addRule('table', {
    filter: 'table',
    replacement: (content) => `\n\n${content.trim()}\n\n`,
  });
  return td;
}

function extractDirectoryLinks(document: Document, baseUrl?: string): string {
  const scope =
    document.querySelector('main, article, [role="main"], .list, .news-list, .content, #content') ??
    document.body;
  if (!scope) return '';
  const items: string[] = [];
  const seen = new Set<string>();
  const anchors = Array.from(scope.querySelectorAll('li a[href], h2 a[href], h3 a[href], h4 a[href], td a[href], article a[href], a[href]'));
  for (const a of anchors) {
    if (a.closest('nav, header, footer, .footer, .header, .nav')) continue;
    const rawHref = (a.getAttribute('href') || '').trim();
    if (!rawHref || rawHref.startsWith('#') || rawHref.startsWith('javascript:')) continue;
    let href = rawHref;
    if (baseUrl) {
      try {
        href = new URL(rawHref, baseUrl).href;
      } catch {
        continue;
      }
    }
    if (!/^https?:\/\//i.test(href) || seen.has(href)) continue;
    const label = (a.textContent || '').replace(/\s+/g, ' ').trim();
    if (label.length < 4) continue;
    seen.add(href);
    items.push(`- [${label}](${href})`);
    if (items.length >= 60) break;
  }
  return items.length >= 5 ? items.join('\n') : '';
}

export function looksLikeSpaShell(html: string, extractedTextLen: number): boolean {
  if (html.length < 1200 || extractedTextLen >= 220) return false;
  return /<script\b|id=["'](?:root|app|__next)["']|__NEXT_DATA__|data-reactroot/i.test(html);
}

function extractReadable(
  html: string,
  url: string | undefined,
  convert: (content: string) => string,
): { title: string; text: string } {
  try {
    const { document } = parseHTML(html);
    if (url) {
      try {
        Object.defineProperty(document, 'documentURI', { value: url, configurable: true });
      } catch {
        /* Ignore read-only documentURI. */
      }
    }
    const pageTitle = (document.title || '').trim();
    const reader = new Readability(document as unknown as Document);
    const article = reader.parse();
    if (article && article.content) {
      const body = convert(article.content);
      if (body) {
        if (body.length < 220) {
          const dirLinks = extractDirectoryLinks(document as unknown as Document, url);
          if (dirLinks) return { title: pageTitle, text: dirLinks };
        }
        return {
          title: (article.title || pageTitle).trim(),
          text: body,
        };
      }
    }
    const dirLinks = extractDirectoryLinks(document as unknown as Document, url);
    if (dirLinks) {
      return { title: pageTitle, text: dirLinks };
    }
  } catch {
    /* Fall back to lightweight HTML stripping if Readability fails. */
  }
  return stripHtmlFallback(html);
}

export function htmlToReadableMarkdown(html: string, url?: string): { title: string; text: string } {
  return extractReadable(html, url, (content) =>
    createTurndown().turndown(content).replace(/\n{3,}/g, '\n\n').trim()
  );
}

export function htmlToReadableText(html: string, url?: string): { title: string; text: string } {
  return extractReadable(html, url, (content) => stripHtmlFallback(content).text);
}
