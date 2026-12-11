import { ipcRenderer } from 'electron';

if (typeof window !== 'undefined' && (location.protocol === 'http:' || location.protocol === 'https:')) {
  const valueSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;

  const setNativeValue = (el: HTMLInputElement | null, val: string) => {
    if (!el || !val) return;
    if (valueSetter) valueSetter.call(el, val);
    else el.value = val;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };

  const isUsernameInput = (el: Element): el is HTMLInputElement => {
    if (!(el instanceof HTMLInputElement)) return false;
    const t = (el.type || 'text').toLowerCase();
    if (!['text', 'email', 'tel', ''].includes(t)) return false;
    if (el.readOnly || el.disabled) return false;
    return true;
  };

  const findLoginPair = (anchor: HTMLElement | null): { user: HTMLInputElement | null; pass: HTMLInputElement | null } => {
    const scope: ParentNode = anchor?.closest('form') || document;
    const passList = Array.from(scope.querySelectorAll<HTMLInputElement>('input[type="password"]')).filter((i) => !i.disabled);
    const pass = (anchor instanceof HTMLInputElement && anchor.type === 'password' ? anchor : passList.find((i) => i.value) || passList[0]) ?? null;
    const inputs = Array.from(scope.querySelectorAll<HTMLInputElement>('input'));
    const passIdx = pass ? inputs.indexOf(pass) : inputs.length;
    let user: HTMLInputElement | null = null;
    for (let i = passIdx - 1; i >= 0; i--) {
      if (isUsernameInput(inputs[i])) {
        user = inputs[i];
        break;
      }
    }
    if (!user && anchor instanceof HTMLInputElement && isUsernameInput(anchor)) user = anchor;
    return { user, pass };
  };

  let lastSentKey = '';
  const reportSubmit = (anchor: HTMLElement | null) => {
    const { user, pass } = findLoginPair(anchor);
    if (!pass || !pass.value) return;
    const username = (user?.value ?? '').trim();
    const key = `${location.origin}|${username}|${pass.value}`;
    if (key === lastSentKey) return;
    lastSentKey = key;
    setTimeout(() => { if (lastSentKey === key) lastSentKey = ''; }, 2000);
    ipcRenderer.send('page:login-submit', {
      url: location.href,
      origin: location.origin,
      username,
      password: pass.value,
    });
  };

  window.addEventListener('submit', (e) => {
    reportSubmit(e.target instanceof HTMLElement ? e.target : null);
  }, true);

  window.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && e.target instanceof HTMLInputElement) {
      const { pass } = findLoginPair(e.target);
      if (pass && pass.value) reportSubmit(e.target);
    }
  }, true);

  let hostEl: HTMLDivElement | null = null;
  let shadow: ShadowRoot | null = null;
  let currentTarget: HTMLInputElement | null = null;

  const hidePopup = () => {
    if (hostEl) hostEl.style.display = 'none';
    currentTarget = null;
  };

  const ensurePopup = () => {
    if (hostEl && shadow) return;
    hostEl = document.createElement('div');
    hostEl.style.cssText = 'position:fixed;z-index:2147483647;display:none;pointer-events:auto;';
    shadow = hostEl.attachShadow({ mode: 'closed' });
    document.documentElement.appendChild(hostEl);
  };

  const showCandidates = (target: HTMLInputElement, items: Array<{ id: string; username: string }>) => {
    if (!items.length || !document.contains(target)) {
      hidePopup();
      return;
    }
    ensurePopup();
    if (!hostEl || !shadow) return;
    currentTarget = target;
    const rect = target.getBoundingClientRect();
    hostEl.style.left = `${Math.max(4, Math.round(rect.left))}px`;
    hostEl.style.top = `${Math.round(rect.bottom + 4)}px`;
    hostEl.style.minWidth = `${Math.max(200, Math.round(rect.width))}px`;
    hostEl.style.display = 'block';

    shadow.innerHTML = '';
    const style = document.createElement('style');
    style.textContent = `
      .menu{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:#fff;border:1px solid #d1d5db;border-radius:6px;box-shadow:0 8px 24px rgba(0,0,0,.14);padding:4px;max-width:320px}
      .item{display:flex;align-items:center;justify-content:space-between;gap:10px;width:100%;border:0;background:transparent;padding:7px 10px;border-radius:4px;cursor:pointer;text-align:left;font-size:12.5px;color:#111827}
      .item:hover{background:#f3f4f6}
      .sub{font-size:11px;color:#6b7280;flex-shrink:0}
    `;
    const menu = document.createElement('div');
    menu.className = 'menu';
    for (const item of items) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'item';
      const name = document.createElement('span');
      name.textContent = item.username || '（无用户名）';
      const sub = document.createElement('span');
      sub.className = 'sub';
      sub.textContent = '使用已保存密码';
      btn.append(name, sub);
      btn.addEventListener('mousedown', (ev) => ev.preventDefault());
      btn.addEventListener('click', async () => {
        try {
          const filled = await ipcRenderer.invoke('page:login-fill', { id: item.id, origin: location.origin });
          if (filled) {
            const pair = findLoginPair(currentTarget);
            if (filled.username && pair.user) setNativeValue(pair.user, filled.username);
            if (filled.password && pair.pass) setNativeValue(pair.pass, filled.password);
          }
        } catch {}
        hidePopup();
      });
      menu.appendChild(btn);
    }
    shadow.append(style, menu);
  };

  window.addEventListener('focusin', async (e) => {
    const target = e.target;
    if (!(target instanceof HTMLInputElement)) return;
    if (target.type !== 'password' && !isUsernameInput(target)) return;
    const { pass } = findLoginPair(target);
    if (!pass) return;
    try {
      const res = await ipcRenderer.invoke('page:login-candidates', { origin: location.origin });
      if (document.activeElement === target && Array.isArray(res?.items) && res.items.length) {
        showCandidates(target, res.items);
      }
    } catch {}
  }, true);

  window.addEventListener('focusout', () => {
    setTimeout(() => {
      if (currentTarget && document.activeElement !== currentTarget) hidePopup();
    }, 120);
  }, true);
}
