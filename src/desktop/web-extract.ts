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
  if (extractedTextLen === 0 && /<script\b/i.test(html)) return true;
  if (html.length < 1200 || extractedTextLen >= 220) return false;
  return /<script\b|id=["'](?:root|app|__next)["']|__NEXT_DATA__|data-reactroot/i.test(html);
}

function stripAtMediaBlocks(css: string): string {
  let out = '';
  let i = 0;
  while (i < css.length) {
    const mediaIdx = css.indexOf('@media', i);
    if (mediaIdx === -1) {
      out += css.slice(i);
      break;
    }
    out += css.slice(i, mediaIdx);
    const openBrace = css.indexOf('{', mediaIdx);
    if (openBrace === -1) break;
    let depth = 1;
    let pos = openBrace + 1;
    while (pos < css.length && depth > 0) {
      if (css[pos] === '{') depth++;
      else if (css[pos] === '}') depth--;
      pos++;
    }
    i = pos;
  }
  return out;
}

function pruneHiddenElements(document: Document): void {
  const hiddenClasses = new Set<string>();
  const styles = Array.from(document.querySelectorAll('style'));
  for (const styleEl of styles) {
    const rawCss = (styleEl.textContent || '').replace(/\/\*[\s\S]*?\*\//g, '');
    const topLevelCss = stripAtMediaBlocks(rawCss);
    const ruleRe = /([^{}]+)\{([^{}]+)\}/g;
    let match: RegExpExecArray | null;
    while ((match = ruleRe.exec(topLevelCss)) !== null) {
      if (!/(?:^|;)\s*display\s*:\s*none\b/i.test(match[2])) continue;
      for (const selector of match[1].split(',')) {
        const trimmed = selector.trim();
        if (/^\.[a-zA-Z_-][a-zA-Z0-9_-]*$/.test(trimmed)) {
          hiddenClasses.add(trimmed.slice(1));
        }
      }
    }
  }

  const candidates = Array.from(document.querySelectorAll('[hidden], [aria-hidden="true"], [style]'));
  for (const el of candidates) {
    if (el.hasAttribute('hidden') || el.getAttribute('aria-hidden') === 'true') {
      el.remove();
      continue;
    }
    const inlineStyle = el.getAttribute('style') || '';
    if (/(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b/i.test(inlineStyle)) {
      el.remove();
    }
  }

  for (const cls of hiddenClasses) {
    try {
      for (const el of Array.from(document.querySelectorAll(`.${cls}`))) {
        el.remove();
      }
    } catch {
      /* Ignore invalid class selectors. */
    }
  }
}

function deduplicateRepeatedSections(text: string): string {
  const lines = text.split('\n');
  if (lines.length < 6) return text;
  const norm = lines.map((line) => line.replace(/\s+/g, ' ').trim());
  const nonEmptyIndices: number[] = [];
  for (let i = 0; i < norm.length; i++) {
    if (norm[i].length > 0) nonEmptyIndices.push(i);
  }
  if (nonEmptyIndices.length < 6) return text;

  const SHINGLE = 3;
  const MIN_DUP_CHARS = 160;
  const firstSeen = new Map<string, number>();
  const skipLine = new Array<boolean>(lines.length).fill(false);

  let pos = 0;
  while (pos + SHINGLE <= nonEmptyIndices.length) {
    const key = `${norm[nonEmptyIndices[pos]]}\u0000${norm[nonEmptyIndices[pos + 1]]}\u0000${norm[nonEmptyIndices[pos + 2]]}`;
    const anchor = firstSeen.get(key);
    if (anchor !== undefined && anchor + SHINGLE <= pos) {
      let matched = 0;
      let chars = 0;
      while (
        pos + matched < nonEmptyIndices.length &&
        anchor + matched < pos &&
        norm[nonEmptyIndices[pos + matched]] === norm[nonEmptyIndices[anchor + matched]]
      ) {
        chars += norm[nonEmptyIndices[pos + matched]].length;
        matched++;
      }
      if (matched >= SHINGLE && chars >= MIN_DUP_CHARS) {
        const startLine = nonEmptyIndices[pos];
        const endLine = nonEmptyIndices[pos + matched - 1];
        for (let lineIdx = startLine; lineIdx <= endLine; lineIdx++) {
          skipLine[lineIdx] = true;
        }
        pos += matched;
        continue;
      }
    } else if (anchor === undefined) {
      firstSeen.set(key, pos);
    }
    pos++;
  }

  if (!skipLine.some(Boolean)) return text;
  return lines
    .filter((_, idx) => !skipLine[idx])
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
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
    pruneHiddenElements(document as unknown as Document);
    const reader = new Readability(document as unknown as Document);
    const article = reader.parse();
    if (article && article.content) {
      const body = deduplicateRepeatedSections(convert(article.content));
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
  const fallback = stripHtmlFallback(html);
  return { title: fallback.title, text: deduplicateRepeatedSections(fallback.text) };
}

export function htmlToReadableMarkdown(html: string, url?: string): { title: string; text: string } {
  return extractReadable(html, url, (content) =>
    createTurndown().turndown(content).replace(/\n{3,}/g, '\n\n').trim()
  );
}

export function htmlToReadableText(html: string, url?: string): { title: string; text: string } {
  return extractReadable(html, url, (content) => stripHtmlFallback(content).text);
}

let defuddleLoader: Promise<typeof import('defuddle/node')> | null = null;
function loadDefuddleNode(): Promise<typeof import('defuddle/node')> {
  if (!defuddleLoader) {
    defuddleLoader = import('defuddle/node');
  }
  return defuddleLoader;
}

/**
 * Modern HTML-to-Markdown extractor powered by Defuddle + linkedom,
 * falling back to directory-link extraction and Readability/Turndown.
 */
export async function extractWebPageMarkdown(html: string, url?: string): Promise<{ title: string; text: string }> {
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
    pruneHiddenElements(document as unknown as Document);
    const { Defuddle } = await loadDefuddleNode();
    const res = await Defuddle(document as unknown as Document, url, { markdown: true });
    const rawContent = typeof res?.content === 'string' ? res.content.trim() : '';
    const cleaned = rawContent
      ? deduplicateRepeatedSections(rawContent)
          .replace(/(?<=\w)\\_(?=\w)/g, '_')
          .replace(/\n{3,}/g, '\n\n')
          .trim()
      : '';
    if (cleaned) {
      if (cleaned.length < 220) {
        const dirLinks = extractDirectoryLinks(document as unknown as Document, url);
        if (dirLinks) return { title: (res?.title || pageTitle).trim(), text: dirLinks };
      }
      return {
        title: (res?.title || pageTitle).trim(),
        text: cleaned,
      };
    }
    const dirLinks = extractDirectoryLinks(document as unknown as Document, url);
    if (dirLinks) {
      return { title: pageTitle, text: dirLinks };
    }
  } catch {
    /* Fall back to Readability/Turndown pipeline on unexpected DOM errors. */
  }
  return htmlToReadableMarkdown(html, url);
}
