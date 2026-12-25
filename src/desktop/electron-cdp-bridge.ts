import crypto from 'node:crypto';
import http from 'node:http';
import type { Duplex } from 'node:stream';
import type { WebContents } from 'electron';

interface BoundTabEntry {
  tabId: string;
  profileId: string;
  wc: WebContents;
  targetId: string;
  pageSessionId: string;
  targetInfo: Record<string, unknown>;
  onDetach: () => void;
  onDestroyed: () => void;
}

const CDP_TOKEN_PATH_RE = /\/cdp\/[0-9a-fA-F]{16,}/g;
export const BEARER_TOKEN_RE = /\bBearer\s+[A-Za-z0-9\-._~+/]+=*/gi;

/**
 * Redacts bridge path tokens and Bearer headers from connection errors, logs, and diagnostics.
 */
export function redactCdpCredentials(text: string, token?: string): string {
  let out = String(text ?? '')
    .replace(CDP_TOKEN_PATH_RE, '/cdp/[REDACTED]')
    .replace(BEARER_TOKEN_RE, 'Bearer [REDACTED]');
  if (token && token.length >= 8) {
    out = out.split(token).join('[REDACTED]');
  }
  return out;
}

interface WsPeer {
  sendJson: (payload: Record<string, unknown>) => void;
  close: () => void;
  subscribedAutoAttach: boolean;
}

function timingSafeEqualUtf8(a: string, b: string): boolean {
  const bufA = Buffer.from(a, 'utf8');
  const bufB = Buffer.from(b, 'utf8');
  if (bufA.length !== bufB.length) return false;
  return crypto.timingSafeEqual(bufA, bufB);
}

/**
 * Authenticated, in-process loopback CDP bridge backed exclusively by Electron's
 * per-WebContents `webContents.debugger` API.
 *
 * Security guarantees:
 * - Zero `--remote-debugging-port` exposure; no `DevToolsActivePort` file on disk.
 * - Requires both a 256-bit per-process random path token AND `Authorization: Bearer <token>`.
 * - Only exposes `WebContents` explicitly attached via `attachTab(tabId, wc)` — never exposes
 *   the Electron main shell `BrowserWindow`, other profiles, or unauthorized tabs.
 */
export class ProtectedElectronCdpBridge {
  private readonly token = crypto.randomBytes(32).toString('hex');
  private server: http.Server | null = null;
  private listeningPort: number | null = null;
  private starting: Promise<void> | null = null;
  private readonly entries = new Map<string, BoundTabEntry>();
  private readonly targetIdToTabId = new Map<string, string>();
  private readonly sessionToTabId = new Map<string, string>();
  private readonly syntheticRootSessions = new Set<string>();
  private readonly browserSessions = new Set<string>();
  private readonly peers = new Set<WsPeer>();
  private activeProfileId: string | null = null;
  private sessionSeq = 0;
  private disposed = false;

  get endpoint(): string {
    if (!this.listeningPort) {
      throw new Error('ProtectedElectronCdpBridge is not started');
    }
    return `ws://127.0.0.1:${this.listeningPort}/cdp/${this.token}`;
  }

  get headers(): Record<string, string> {
    return { Authorization: `Bearer ${this.token}` };
  }

  get port(): number | null {
    return this.listeningPort;
  }

  sanitizeError(error: unknown): string {
    const raw = error instanceof Error ? error.message : String(error ?? '');
    return redactCdpCredentials(raw, this.token);
  }

  getBoundProfile(tabId: string): string | undefined {
    return this.entries.get(tabId)?.profileId;
  }

  getActiveProfile(): string | null {
    return this.activeProfileId;
  }

  setActiveProfile(profileId: string): void {
    const next = profileId || null;
    for (const [tabId, entry] of [...this.entries.entries()]) {
      if (next && entry.profileId && entry.profileId !== next) {
        this.removeEntry(tabId, true);
      } else if (!next) {
        this.removeEntry(tabId, true);
      }
    }
    this.activeProfileId = next;
  }

  detachProfile(profileId: string): void {
    for (const [tabId, entry] of [...this.entries.entries()]) {
      if (entry.profileId === profileId) {
        this.removeEntry(tabId, true);
      }
    }
    if (this.activeProfileId === profileId) {
      this.activeProfileId = null;
    }
  }

  detachAll(): void {
    for (const tabId of [...this.entries.keys()]) {
      this.removeEntry(tabId, true);
    }
    this.activeProfileId = null;
  }

  async ensureStarted(): Promise<{ endpoint: string; headers: Record<string, string> }> {
    if (this.disposed) {
      throw new Error('ProtectedElectronCdpBridge has been disposed');
    }
    if (this.server && this.listeningPort) {
      return { endpoint: this.endpoint, headers: this.headers };
    }
    if (!this.starting) {
      this.starting = new Promise<void>((resolve, reject) => {
        const server = http.createServer((_req, res) => {
          res.writeHead(403, { 'Content-Type': 'text/plain; charset=utf-8' });
          res.end('Forbidden');
        });
        server.on('upgrade', (req, socket) => this.handleUpgrade(req, socket));
        server.once('error', reject);
        server.listen(0, '127.0.0.1', () => {
          server.off('error', reject);
          const addr = server.address();
          if (!addr || typeof addr === 'string') {
            reject(new Error('Failed to bind loopback port for ProtectedElectronCdpBridge'));
            return;
          }
          this.server = server;
          this.listeningPort = addr.port;
          resolve();
        });
      }).finally(() => {
        this.starting = null;
      });
    }
    await this.starting;
    return { endpoint: this.endpoint, headers: this.headers };
  }

  /**
   * Explicitly authorizes and attaches a single tab's `WebContents` to the bridge.
   * Returns its authoritative Chromium CDP `targetId`.
   */
  async attachTab(
    tabId: string,
    wc: WebContents,
    profileId = '',
  ): Promise<{ targetId: string; endpoint: string; headers: Record<string, string> }> {
    if (this.disposed) {
      throw new Error('ProtectedElectronCdpBridge has been disposed');
    }
    if (!wc || wc.isDestroyed()) {
      throw new Error('目标标签页已销毁');
    }
    if (profileId && this.activeProfileId && this.activeProfileId !== profileId && this.entries.size > 0) {
      throw new Error('跨身份标签页访问被拒绝：当前浏览器桥已绑定其他身份');
    }
    if (profileId) {
      this.activeProfileId = profileId;
    }
    const conn = await this.ensureStarted();

    const existing = this.entries.get(tabId);
    if (existing && existing.wc === wc && !wc.isDestroyed()) {
      if (profileId && existing.profileId && existing.profileId !== profileId) {
        this.detachTab(tabId);
      } else {
        if (profileId && !existing.profileId) existing.profileId = profileId;
        return { targetId: existing.targetId, ...conn };
      }
    }
    if (existing) {
      this.detachTab(tabId);
    }

    if (typeof wc.getURL === 'function' && !wc.getURL() && typeof wc.loadURL === 'function') {
      await wc.loadURL('about:blank').catch(() => {});
    }

    if (!wc.debugger.isAttached()) {
      wc.debugger.attach('1.3');
    }
    const infoRes = await wc.debugger.sendCommand('Target.getTargetInfo');
    const rawInfo = (infoRes?.targetInfo ?? {}) as Record<string, unknown>;
    const targetId = String(rawInfo.targetId || '');
    if (!targetId) {
      throw new Error('无法获取目标标签页的权威 CDP targetId');
    }
    const pageSessionId = `dv-page-${targetId}`;

    const onDetach = () => {
      this.removeEntry(tabId, false);
    };
    const onDestroyed = () => {
      this.removeEntry(tabId, false);
    };

    const entry: BoundTabEntry = {
      tabId,
      profileId,
      wc,
      targetId,
      pageSessionId,
      targetInfo: { ...rawInfo, targetId, type: 'page', attached: true },
      onDetach,
      onDestroyed,
    };

    this.entries.set(tabId, entry);
    this.targetIdToTabId.set(targetId, tabId);
    this.sessionToTabId.set(pageSessionId, tabId);
    this.syntheticRootSessions.add(pageSessionId);

    wc.debugger.on('detach', onDetach);
    wc.once('destroyed', onDestroyed);

    // Notify any connected Playwright client that already called Target.setAutoAttach
    const liveInfo = this.buildTargetInfo(entry);
    for (const peer of this.peers) {
      if (peer.subscribedAutoAttach) {
        peer.sendJson({
          method: 'Target.attachedToTarget',
          params: {
            sessionId: entry.pageSessionId,
            targetInfo: liveInfo,
            waitingForDebugger: false,
          },
        });
      }
    }

    return { targetId, ...conn };
  }

  detachTab(tabId: string): void {
    this.removeEntry(tabId, true);
  }

  private removeEntry(tabId: string, detachDebugger: boolean): void {
    const entry = this.entries.get(tabId);
    if (!entry) return;
    this.entries.delete(tabId);
    this.targetIdToTabId.delete(entry.targetId);
    for (const [sid, tid] of [...this.sessionToTabId.entries()]) {
      if (tid === tabId) {
        this.sessionToTabId.delete(sid);
        this.syntheticRootSessions.delete(sid);
      }
    }
    try {
      entry.wc.debugger.off('detach', entry.onDetach);
    } catch {
      // ignore
    }
    try {
      entry.wc.off('destroyed', entry.onDestroyed);
    } catch {
      // ignore
    }
    if (detachDebugger) {
      try {
        if (!entry.wc.isDestroyed() && entry.wc.debugger.isAttached()) {
          entry.wc.debugger.detach();
        }
      } catch {
        // ignore
      }
    }
    for (const peer of this.peers) {
      if (peer.subscribedAutoAttach) {
        peer.sendJson({
          method: 'Target.detachedFromTarget',
          params: { sessionId: entry.pageSessionId, targetId: entry.targetId },
        });
      }
    }
  }

  private buildTargetInfo(entry: BoundTabEntry): Record<string, unknown> {
    let url = String(entry.targetInfo.url ?? '');
    let title = String(entry.targetInfo.title ?? '');
    try {
      if (!entry.wc.isDestroyed()) {
        url = entry.wc.getURL();
        title = entry.wc.getTitle();
      }
    } catch {
      // ignore
    }
    return {
      ...entry.targetInfo,
      targetId: entry.targetId,
      type: 'page',
      attached: true,
      url,
      title,
    };
  }

  private handleUpgrade(req: http.IncomingMessage, socket: Duplex): void {
    const expectedPath = `/cdp/${this.token}`;
    const expectedAuth = `Bearer ${this.token}`;
    const reqUrl = String(req.url || '');
    const reqAuth = String(req.headers['authorization'] || '');

    if (!timingSafeEqualUtf8(reqUrl, expectedPath) || !timingSafeEqualUtf8(reqAuth, expectedAuth)) {
      socket.write('HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n');
      socket.destroy();
      return;
    }

    const wsKey = req.headers['sec-websocket-key'];
    if (typeof wsKey !== 'string' || !wsKey) {
      socket.write('HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n');
      socket.destroy();
      return;
    }

    const accept = crypto
      .createHash('sha1')
      .update(`${wsKey}258EAFA5-E914-47DA-95CA-C5AB0DC85B11`)
      .digest('base64');
    socket.write(
      'HTTP/1.1 101 Switching Protocols\r\n' +
        'Upgrade: websocket\r\n' +
        'Connection: Upgrade\r\n' +
        `Sec-WebSocket-Accept: ${accept}\r\n\r\n`,
    );

    const sendText = (text: string) => {
      if (socket.destroyed) return;
      const payload = Buffer.from(text, 'utf8');
      let header: Buffer;
      if (payload.length < 126) {
        header = Buffer.from([0x81, payload.length]);
      } else if (payload.length < 65536) {
        header = Buffer.alloc(4);
        header[0] = 0x81;
        header[1] = 126;
        header.writeUInt16BE(payload.length, 2);
      } else {
        header = Buffer.alloc(10);
        header[0] = 0x81;
        header[1] = 127;
        header.writeBigUInt64BE(BigInt(payload.length), 2);
      }
      socket.write(Buffer.concat([header, payload]));
    };

    const peer: WsPeer = {
      sendJson: (payload) => sendText(JSON.stringify(payload)),
      close: () => {
        if (!socket.destroyed) socket.end();
      },
      subscribedAutoAttach: false,
    };
    this.peers.add(peer);

    // Attach debugger event listeners for all currently bound and newly bound tabs.
    const debuggerListeners = new Map<WebContents, (_event: Electron.Event, method: string, params: Record<string, unknown>, sessionId?: string) => void>();
    const syncDebuggerListeners = () => {
      for (const entry of this.entries.values()) {
        if (entry.wc.isDestroyed() || debuggerListeners.has(entry.wc)) continue;
        const listener = (_event: Electron.Event, method: string, params: Record<string, unknown>, childSessionId?: string) => {
          // Track OOPIF/worker child sessions so commands for them route back to this tab's WebContents.
          if (method === 'Target.attachedToTarget' && typeof params?.sessionId === 'string') {
            this.sessionToTabId.set(params.sessionId, entry.tabId);
          } else if (method === 'Target.detachedFromTarget' && typeof params?.sessionId === 'string') {
            this.sessionToTabId.delete(params.sessionId);
          }
          peer.sendJson({
            method,
            params,
            sessionId: childSessionId || entry.pageSessionId,
          });
        };
        entry.wc.debugger.on('message', listener);
        debuggerListeners.set(entry.wc, listener);
      }
    };
    syncDebuggerListeners();

    let buffer = Buffer.alloc(0);
    let fragments: Buffer[] = [];

    socket.on('data', (chunk: Buffer) => {
      buffer = Buffer.concat([buffer, chunk]);
      while (buffer.length >= 2) {
        const fin = (buffer[0] & 0x80) !== 0;
        const opcode = buffer[0] & 0x0f;
        const masked = (buffer[1] & 0x80) !== 0;
        let len = buffer[1] & 0x7f;
        let offset = 2;
        if (len === 126) {
          if (buffer.length < 4) return;
          len = buffer.readUInt16BE(2);
          offset = 4;
        } else if (len === 127) {
          if (buffer.length < 10) return;
          len = Number(buffer.readBigUInt64BE(2));
          offset = 10;
        }
        const maskLen = masked ? 4 : 0;
        if (buffer.length < offset + maskLen + len) return;
        const mask = masked ? buffer.subarray(offset, offset + 4) : null;
        const data = Buffer.from(buffer.subarray(offset + maskLen, offset + maskLen + len));
        buffer = buffer.subarray(offset + maskLen + len);
        if (mask) {
          for (let i = 0; i < data.length; i++) data[i] ^= mask[i & 3];
        }
        if (opcode === 0x8) {
          socket.end();
          return;
        }
        if (opcode === 0x9) {
          socket.write(Buffer.concat([Buffer.from([0x8a, data.length]), data]));
          continue;
        }
        if (opcode === 0x1 || opcode === 0x0) {
          fragments.push(data);
          if (fin) {
            const rawMsg = Buffer.concat(fragments).toString('utf8');
            fragments = [];
            syncDebuggerListeners();
            void this.handleCdpMessage(peer, rawMsg);
          }
        }
      }
    });

    const cleanup = () => {
      this.peers.delete(peer);
      for (const [wc, listener] of debuggerListeners.entries()) {
        try {
          if (!wc.isDestroyed()) wc.debugger.off('message', listener);
        } catch {
          // ignore
        }
      }
      debuggerListeners.clear();
    };
    socket.once('close', cleanup);
    socket.once('error', cleanup);
  }

  private async handleCdpMessage(peer: WsPeer, raw: string): Promise<void> {
    let msg: { id?: number; method?: string; params?: Record<string, unknown>; sessionId?: string };
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }
    const { id, method, params, sessionId } = msg;
    if (typeof id !== 'number' || typeof method !== 'string') return;

    const isBrowserLevel = !sessionId || this.browserSessions.has(sessionId);
    const reply = (result: Record<string, unknown>) =>
      peer.sendJson(sessionId ? { id, sessionId, result } : { id, result });
    const replyError = (message: string) =>
      peer.sendJson(sessionId ? { id, sessionId, error: { code: -32000, message } } : { id, error: { code: -32000, message } });

    try {
      if (isBrowserLevel) {
        if (method === 'Target.attachToBrowserTarget') {
          const bsid = `dv-browser-${++this.sessionSeq}`;
          this.browserSessions.add(bsid);
          reply({ sessionId: bsid });
          return;
        }
        if (method === 'Browser.getVersion') {
          const first = this.entries.values().next().value as BoundTabEntry | undefined;
          const ua = first && !first.wc.isDestroyed() ? first.wc.getUserAgent() : '';
          reply({
            protocolVersion: '1.3',
            product: `Chrome/${process.versions.chrome || '130.0.0.0'}`,
            revision: '0',
            userAgent: ua,
            jsVersion: process.versions.v8 || '',
          });
          return;
        }
        if (method === 'Target.getBrowserContexts') {
          reply({ browserContextIds: [] });
          return;
        }
        if (method === 'Target.setAutoAttach') {
          peer.subscribedAutoAttach = true;
          for (const entry of this.entries.values()) {
            if (entry.wc.isDestroyed()) continue;
            if (this.activeProfileId && entry.profileId && entry.profileId !== this.activeProfileId) continue;
            peer.sendJson({
              method: 'Target.attachedToTarget',
              params: {
                sessionId: entry.pageSessionId,
                targetInfo: this.buildTargetInfo(entry),
                waitingForDebugger: false,
              },
            });
          }
          reply({});
          return;
        }
        if (method === 'Target.setDiscoverTargets') {
          reply({});
          return;
        }
        if (method === 'Target.getTargets') {
          const targetInfos = [...this.entries.values()]
            .filter((e) => !e.wc.isDestroyed() && (!this.activeProfileId || !e.profileId || e.profileId === this.activeProfileId))
            .map((e) => this.buildTargetInfo(e));
          reply({ targetInfos });
          return;
        }
        if (method === 'Target.attachToTarget') {
          const reqTargetId = String(params?.targetId || '');
          const tabId = this.targetIdToTabId.get(reqTargetId);
          const entry = tabId ? this.entries.get(tabId) : undefined;
          if (!entry || entry.wc.isDestroyed()) {
            replyError(`Target not authorized or not found: ${reqTargetId}`);
            return;
          }
          const attachedSessionId = `dv-attach-${++this.sessionSeq}-${entry.targetId}`;
          this.sessionToTabId.set(attachedSessionId, entry.tabId);
          this.syntheticRootSessions.add(attachedSessionId);
          reply({ sessionId: attachedSessionId });
          return;
        }
        if (method === 'Target.detachFromTarget') {
          const detachSid = String(params?.sessionId || '');
          if (detachSid) {
            this.browserSessions.delete(detachSid);
            if (this.syntheticRootSessions.has(detachSid)) {
              const tabId = this.sessionToTabId.get(detachSid);
              const entry = tabId ? this.entries.get(tabId) : undefined;
              if (!entry || detachSid !== entry.pageSessionId) {
                this.sessionToTabId.delete(detachSid);
                this.syntheticRootSessions.delete(detachSid);
              }
            }
          }
          reply({});
          return;
        }
        if (method === 'Target.getTargetInfo') {
          const reqTargetId = String(params?.targetId || '');
          if (!reqTargetId) {
            reply({
              targetInfo: {
                targetId: 'dv-agent-browser',
                type: 'browser',
                title: 'DV-AGENT',
                url: '',
                attached: true,
                canAccessOpener: false,
              },
            });
            return;
          }
          const tabId = this.targetIdToTabId.get(reqTargetId);
          const entry = tabId ? this.entries.get(tabId) : undefined;
          if (!entry || entry.wc.isDestroyed()) {
            replyError(`Target not found: ${reqTargetId}`);
            return;
          }
          reply({ targetInfo: this.buildTargetInfo(entry) });
          return;
        }
        if (method === 'Target.createTarget' || method === 'Target.closeTarget') {
          replyError('Tab creation/closing is controlled by DesktopHost');
          return;
        }
        // Harmless browser-level housekeeping commands used by Playwright
        reply({});
        return;
      }

      // Session-scoped command
      const tabId = this.sessionToTabId.get(sessionId);
      const entry = tabId ? this.entries.get(tabId) : undefined;
      if (!entry || entry.wc.isDestroyed()) {
        peer.sendJson({ id, sessionId, error: { code: -32000, message: 'Target session closed or unauthorized' } });
        return;
      }

      const forwardedSessionId = this.syntheticRootSessions.has(sessionId) ? undefined : sessionId;
      if (method === 'Target.getTargetInfo' && !forwardedSessionId) {
        peer.sendJson({ id, sessionId, result: { targetInfo: this.buildTargetInfo(entry) } });
        return;
      }

      const result = await entry.wc.debugger.sendCommand(method, params || {}, forwardedSessionId);
      peer.sendJson({ id, sessionId, result: result ?? {} });
    } catch (error) {
      peer.sendJson({
        id,
        ...(sessionId ? { sessionId } : {}),
        error: {
          code: -32000,
          message: this.sanitizeError(error),
        },
      });
    }
  }

  async dispose(): Promise<void> {
    this.disposed = true;
    for (const tabId of [...this.entries.keys()]) {
      this.removeEntry(tabId, true);
    }
    for (const peer of [...this.peers]) {
      peer.close();
    }
    this.peers.clear();
    if (this.server) {
      const s = this.server;
      this.server = null;
      this.listeningPort = null;
      await new Promise<void>((resolve) => s.close(() => resolve()));
    }
  }
}
