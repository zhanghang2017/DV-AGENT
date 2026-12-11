import type { Repository } from './repository.js';

export interface PendingLogin {
  profileId: string;
  origin: string;
  username: string;
  password: string;
  submittedUrl: string;
  submittedAt: number;
}

export function normalizeOrigin(raw: unknown): string {
  if (typeof raw !== 'string' || !raw.trim()) return '';
  try {
    const u = new URL(raw.trim());
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return '';
    return u.origin;
  } catch {
    return '';
  }
}

export class PasswordManager {
  private pending = new Map<string, PendingLogin>();

  constructor(private repository: Repository) {}

  async list(profileId: string, query = '') {
    if (!profileId) return { items: [], neverList: [] };
    return this.repository.call('loginList', { profileId, query });
  }

  async candidates(profileId: string, rawOrigin: string) {
    const origin = normalizeOrigin(rawOrigin);
    if (!profileId || !origin) return { items: [], neverSave: false };
    return this.repository.call('loginCandidates', { profileId, origin });
  }

  async reveal(profileId: string, id: string, touch = false) {
    if (!profileId) throw new Error('无痕模式不支持读取已保存密码');
    const row = await this.repository.call('loginGet', { profileId, id });
    if (!row || row.neverSave) throw new Error('凭据不存在');
    const password = row.passwordEnc ? await this.repository.credentials.decrypt(row.passwordEnc) : '';
    if (touch) await this.repository.call('loginTouch', { profileId, id });
    return { id: row.id, origin: row.origin, username: row.username, password };
  }

  async save(profileId: string, args: { id?: string; origin: string; username: string; password: string }) {
    if (!profileId) throw new Error('无痕模式不支持保存密码');
    const origin = normalizeOrigin(args.origin);
    if (!origin) throw new Error('仅支持 HTTP(S) 站点');
    if (typeof args.password !== 'string' || !args.password) throw new Error('密码不能为空');
    const username = typeof args.username === 'string' ? args.username.trim().slice(0, 300) : '';
    const passwordEnc = await this.repository.credentials.encrypt(args.password);
    return this.repository.call('loginSave', {
      profileId,
      id: args.id,
      origin,
      signonRealm: origin,
      username,
      passwordEnc,
    });
  }

  async neverSave(profileId: string, rawOrigin: string) {
    if (!profileId) return null;
    const origin = normalizeOrigin(rawOrigin);
    if (!origin) throw new Error('仅支持 HTTP(S) 站点');
    return this.repository.call('loginNeverSave', { profileId, origin });
  }

  async remove(profileId: string, id: string) {
    if (!profileId) return false;
    return this.repository.call('loginRemove', { profileId, id });
  }

  async stageSubmission(
    tabId: string,
    profileId: string,
    payload: { url?: string; origin?: string; username?: string; password?: string }
  ): Promise<boolean> {
    if (!tabId || !profileId) return false;
    const origin = normalizeOrigin(payload.origin || payload.url);
    const password = typeof payload.password === 'string' ? payload.password : '';
    const username = typeof payload.username === 'string' ? payload.username.trim().slice(0, 300) : '';
    if (!origin || !password || password.length > 4096) return false;

    const { items, neverSave } = await this.candidates(profileId, origin);
    if (neverSave) return false;

    const existing = (items ?? []).find((item: any) => item.username === username);
    if (existing) {
      try {
        const revealed = await this.reveal(profileId, existing.id, false);
        if (revealed.password === password) {
          await this.repository.call('loginTouch', { profileId, id: existing.id });
          this.pending.delete(tabId);
          return false;
        }
      } catch {}
    }

    this.pending.set(tabId, {
      profileId,
      origin,
      username,
      password,
      submittedUrl: typeof payload.url === 'string' ? payload.url : origin,
      submittedAt: Date.now(),
    });
    return true;
  }

  peekPending(tabId: string): PendingLogin | undefined {
    const item = this.pending.get(tabId);
    if (!item) return undefined;
    if (Date.now() - item.submittedAt > 120_000) {
      this.pending.delete(tabId);
      return undefined;
    }
    return item;
  }

  takePending(tabId: string): PendingLogin | undefined {
    const item = this.peekPending(tabId);
    if (item) this.pending.delete(tabId);
    return item;
  }

  clearPending(tabId: string) {
    this.pending.delete(tabId);
  }
}
