import { createHash } from 'node:crypto';

/** Canonical page identity hash shared across browser tools, tab.state, and Python runtime. */
export function createPageKey(url: unknown): string {
  const raw = typeof url === 'string' ? url.trim() : '';
  if (!raw) return '';
  return createHash('sha256').update(raw.split('#')[0]).digest('hex');
}
