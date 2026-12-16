/**
 * Session-scoped TLS certificate error tracking and explicit user bypass policy.
 *
 * Matches Chrome's security boundary: certificate exceptions are isolated per
 * Electron Session (profile / incognito partition) and bound to (origin, fingerprint).
 */

export interface CertSummary {
  subjectName?: string;
  issuerName?: string;
  validStart?: number;
  validExpiry?: number;
  fingerprint?: string;
}

export interface CertErrorInfo {
  url: string;
  host: string;
  code: number;
  description: string;
  error: string;
  subjectName: string;
  issuerName: string;
  validExpiry: number;
  fingerprint: string;
}

export interface SessionLike {
  [key: string]: any;
}

export interface WebContentsLike {
  id: number;
  session: SessionLike;
}

interface PendingCertEntry {
  url: string;
  origin: string;
  host: string;
  error: string;
  subjectName: string;
  issuerName: string;
  validExpiry: number;
  fingerprint: string;
  recordedAt: number;
}

const PENDING_TTL_MS = 15_000;

/** Returns true when a Chromium load failure code or description represents a TLS certificate error. */
export function isCertificateError(code: number, description = ''): boolean {
  if (Number.isInteger(code) && code <= -200 && code >= -299) return true;
  const upper = String(description || '').toUpperCase();
  return upper.includes('ERR_CERT_') || upper.includes('ERR_SSL_PINNED') || upper.includes('ERR_CERTIFICATE_');
}

export function normalizeCertOrigin(rawUrl: string): { origin: string; host: string } {
  try {
    const parsed = new URL(rawUrl);
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
      return { origin: '', host: '' };
    }
    return { origin: parsed.origin, host: parsed.host || parsed.hostname };
  } catch {
    return { origin: '', host: '' };
  }
}

function normalizeErrorCodeText(rawError: string): string {
  const text = String(rawError || '').trim();
  if (!text) return 'ERR_CERT_INVALID';
  return text.replace(/^net::/i, '');
}

/**
 * Manages per-session explicit certificate bypasses and correlates
 * `app.on('certificate-error')` events with main-frame `did-fail-load`.
 */
export class CertificatePolicy {
  private allowedBySession = new WeakMap<object, Map<string, string>>();
  private pendingByWebContents = new Map<number, PendingCertEntry[]>();

  /** Handles Electron `certificate-error` event; returns whether the request should be allowed. */
  handleCertificateError(
    wc: WebContentsLike,
    url: string,
    error: string,
    certificate?: CertSummary | null,
  ): { allow: boolean } {
    const { origin, host } = normalizeCertOrigin(url);
    const fingerprint = String(certificate?.fingerprint ?? '').trim();
    if (origin && this.isAllowed(wc?.session, origin, fingerprint)) {
      return { allow: true };
    }

    if (wc && typeof wc.id === 'number') {
      this.prunePending(wc.id);
      const list = this.pendingByWebContents.get(wc.id) ?? [];
      list.push({
        url,
        origin,
        host,
        error: normalizeErrorCodeText(error),
        subjectName: String(certificate?.subjectName ?? '').trim(),
        issuerName: String(certificate?.issuerName ?? '').trim(),
        validExpiry: typeof certificate?.validExpiry === 'number' ? certificate.validExpiry : 0,
        fingerprint,
        recordedAt: Date.now(),
      });
      if (list.length > 10) list.shift();
      this.pendingByWebContents.set(wc.id, list);
    }
    return { allow: false };
  }

  /** Consumes the most recent pending certificate error matching `url` (or same origin) for a webContents. */
  consumePendingError(webContentsId: number, url: string, code = 0, description = ''): CertErrorInfo | null {
    this.prunePending(webContentsId);
    const list = this.pendingByWebContents.get(webContentsId);
    const { origin, host } = normalizeCertOrigin(url);
    let matched: PendingCertEntry | undefined;
    if (list && list.length) {
      let idx = list.findIndex((item) => item.url === url);
      if (idx < 0 && origin) idx = list.findIndex((item) => item.origin === origin);
      if (idx < 0 && isCertificateError(code, description)) idx = list.length - 1;
      if (idx >= 0) {
        matched = list.splice(idx, 1)[0];
        if (!list.length) this.pendingByWebContents.delete(webContentsId);
      }
    }

    if (!matched && !isCertificateError(code, description)) {
      return null;
    }

    const cleanDesc = normalizeErrorCodeText(description || matched?.error || '');
    return {
      url: matched?.url || url,
      host: matched?.host || host || url,
      code,
      description: cleanDesc,
      error: matched?.error || cleanDesc,
      subjectName: matched?.subjectName ?? '',
      issuerName: matched?.issuerName ?? '',
      validExpiry: matched?.validExpiry ?? 0,
      fingerprint: matched?.fingerprint ?? '',
    };
  }

  /** Grants an explicit, session-scoped bypass for `(origin, fingerprint)`. */
  allow(session: SessionLike | null | undefined, url: string, fingerprint = ''): boolean {
    if (!session || typeof session !== 'object') return false;
    const { origin } = normalizeCertOrigin(url);
    if (!origin) return false;
    let map = this.allowedBySession.get(session);
    if (!map) {
      map = new Map<string, string>();
      this.allowedBySession.set(session, map);
    }
    map.set(origin, String(fingerprint ?? '').trim());
    return true;
  }

  /** Checks whether `(origin, fingerprint)` is explicitly allowed for the given session. */
  isAllowed(session: SessionLike | null | undefined, url: string, fingerprint = ''): boolean {
    if (!session || typeof session !== 'object') return false;
    const { origin } = normalizeCertOrigin(url);
    if (!origin) return false;
    const map = this.allowedBySession.get(session);
    if (!map || !map.has(origin)) return false;
    const allowedFp = map.get(origin) ?? '';
    const currentFp = String(fingerprint ?? '').trim();
    // If both fingerprints are known, require an exact match so a changed/MITM cert re-prompts.
    if (allowedFp && currentFp) return allowedFp === currentFp;
    return true;
  }

  /** Returns true when `url`'s origin has an active unsafe-certificate bypass in `session`. */
  isBypassed(session: SessionLike | null | undefined, url: string): boolean {
    if (!session || typeof session !== 'object') return false;
    const { origin } = normalizeCertOrigin(url);
    if (!origin) return false;
    const map = this.allowedBySession.get(session);
    return !!map?.has(origin);
  }

  /** Clears pending unconsumed errors for a webContents (e.g., on new navigation or close). */
  clearPending(webContentsId: number): void {
    this.pendingByWebContents.delete(webContentsId);
  }

  private prunePending(webContentsId: number): void {
    const list = this.pendingByWebContents.get(webContentsId);
    if (!list) return;
    const cutoff = Date.now() - PENDING_TTL_MS;
    const kept = list.filter((item) => item.recordedAt >= cutoff);
    if (kept.length) this.pendingByWebContents.set(webContentsId, kept);
    else this.pendingByWebContents.delete(webContentsId);
  }
}
