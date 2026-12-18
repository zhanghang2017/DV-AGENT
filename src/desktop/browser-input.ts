import { createHash } from 'node:crypto';
import { realpath, stat } from 'node:fs/promises';
import path from 'node:path';
import { bounded, precheckError } from './control.js';
import {
  callOnBackendNode,
  dispatchDrag,
  dispatchKeyCombo,
  dispatchMouse,
  setFileInputFiles,
  setFileInputFilesByBackendNode,
  type MouseAction,
} from './browser-cdp.js';
import { framePointToPage, type EvalFrameIdentity } from './browser-eval-context.js';
import { getFrames, handoffPageUrl } from './browser-read.js';
import type { BrowserSnapshot, BrowserToolsHost } from './browser-tools.js';

function sleepAbortable(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(signal.reason ?? new Error('已取消'));
      return;
    }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal.reason ?? new Error('已取消'));
    };
    signal.addEventListener('abort', onAbort, { once: true });
  });
}

async function inspectCriticalTarget(
  runner: any,
  target: { ref?: string; point?: { x: number; y: number }; activeElement?: boolean },
  currentURL: string,
  revision: number,
  signal: AbortSignal,
  backendNodeId?: number,
  identity?: EvalFrameIdentity,
) {
  const inspectBody = `(e) => {
    if(!e||!e.isConnected)return {found:false};
    const tag=(e.tagName||'').toLowerCase();
    const type=(e.getAttribute?.('type')||'').toLowerCase();
    const label=(e.getAttribute?.('aria-label')||e.innerText||e.value||e.getAttribute?.('title')||e.getAttribute?.('name')||'').replace(/\\s+/g,' ').trim().slice(0,120);
    const form=e.form||e.closest?.('form');
    const formAction=form?(form.getAttribute('action')||location.href):'';
    const fields=[];
    if(form&&form.querySelectorAll){
      for(const f of form.querySelectorAll('input,textarea,select')){
        if(fields.length>=6)break;
        const ft=(f.getAttribute('type')||'').toLowerCase();
        if(['hidden','submit','button','reset','image'].includes(ft))continue;
        const fn=(f.getAttribute('aria-label')||f.getAttribute('name')||f.getAttribute('placeholder')||ft||f.tagName.toLowerCase()).trim().slice(0,40);
        const fv=ft==='password'?'[已填写密码]':String(f.value??'').replace(/\\s+/g,' ').trim().slice(0,60);
        if(fv)fields.push({name:fn,value:fv});
      }
    }
    const isSubmitButton=(tag==='button'&&(!type||type==='submit'))||(tag==='input'&&['submit','image'].includes(type))||(e.getAttribute?.('role')==='button');
    const isDangerText=/(submit|send|pay|purchase|buy|order|confirm|delete|remove|publish|transfer|checkout|提交|发送|确认|支付|下单|购买|删除|发布|转账|授权)/i.test(label);
    const critical=Boolean((isSubmitButton&&(form||isDangerText))||isDangerText);
    return {found:true,critical,tag,type,label,formAction,fields};
  }`;
  const locator = target.ref
    ? `globalThis.__agentElements?.get(${JSON.stringify(target.ref)})`
    : target.point
      ? `document.elementFromPoint(${Number(target.point.x)},${Number(target.point.y)})`
      : `document.activeElement`;
  const raw = backendNodeId
    ? await callOnBackendNode<{
        found: boolean;
        critical?: boolean;
        tag?: string;
        type?: string;
        label?: string;
        formAction?: string;
        fields?: Array<{ name: string; value: string }>;
      } | null>(runner, backendNodeId, `function(){return (${inspectBody})(this);}`, signal, identity)
    : ((await bounded(
        runner.executeJavaScriptInIsolatedWorld(999, [{ code: `(() => (${inspectBody})(${locator}))()` }]),
        signal,
      )) as {
        found: boolean;
        critical?: boolean;
        tag?: string;
        type?: string;
        label?: string;
        formAction?: string;
        fields?: Array<{ name: string; value: string }>;
      } | null);
  const info = raw ?? { found: false };
  const origin = (() => {
    try {
      return new URL(currentURL).origin;
    } catch {
      return '';
    }
  })();
  const fingerprint = createHash('sha256')
    .update(
      JSON.stringify({
        origin,
        url: currentURL,
        revision,
        tag: info.tag ?? '',
        type: info.type ?? '',
        label: info.label ?? '',
        formAction: info.formAction ?? '',
        fields: info.fields ?? [],
      }),
    )
    .digest('hex');
  return { ...info, origin, fingerprint };
}

async function authorizeCritical(
  host: BrowserToolsHost,
  actionName: string,
  tab: { id: string; revision: number; title?: string },
  wc: any,
  runner: any,
  target: { ref?: string; point?: { x: number; y: number }; activeElement?: boolean },
  currentURL: string,
  revision: number,
  authorize: (scope: string, detail: string, options?: { critical?: boolean }) => Promise<void>,
  signal: AbortSignal,
) {
  const backendNodeId = target.ref ? host.snapshots.get(tab.id)?.backendNodeIds?.get(target.ref) : undefined;
  const identity = host.evalIdentity(host.snapshots.get(tab.id), target.ref);
  const before = await inspectCriticalTarget(backendNodeId ? wc : runner, target, currentURL, revision, signal, backendNodeId, identity);
  if (!before.found || !before.critical) return;
  const pageTitle = wc.getTitle?.() || tab.title || currentURL;
  const summary = before.fields?.length
    ? before.fields.map((f) => `${f.name}: ${f.value}`).join(' | ')
    : '无法自动核实提交对象与表单内容，建议确认页面信息或改由人工接管完成';
  const detail = [
    `[关键动作确认] ${actionName}`,
    `目标站点: ${before.origin}`,
    `页面: ${pageTitle}`,
    `操作元素: ${before.label || before.tag || '未命名控件'}`,
    ...(before.formAction ? [`表单目标: ${before.formAction}`] : []),
    `数据摘要: ${summary}`,
  ].join('\n');
  await authorize('web:' + before.origin, detail, { critical: true });
  signal.throwIfAborted();
  if (tab.revision !== revision || wc.getURL() !== currentURL) throw new Error('页面已变化，原确认已失效，请重新核实');
  const after = await inspectCriticalTarget(backendNodeId ? wc : runner, target, currentURL, revision, signal, backendNodeId, identity);
  if (!after.found || after.fingerprint !== before.fingerprint) throw new Error('目标页面、收件人或表单内容已变化，原确认已失效，请重新核实');
}

async function getElementCenter(
  host: BrowserToolsHost,
  wc: any,
  snapshot: BrowserSnapshot,
  ref: string,
  signal: AbortSignal,
): Promise<{ x: number; y: number }> {
  const backendNodeId = snapshot.backendNodeIds?.get(ref);
  if (backendNodeId) {
    const pos = await callOnBackendNode<{ x?: number; y?: number } | null>(
      wc,
      backendNodeId,
      `function() {
        if (!this || !this.isConnected) throw new Error('元素已失效，请重新读取网页');
        this.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
        const r = this.getBoundingClientRect();
        if (!r.width && !r.height) throw new Error('目标元素不可见');
        return { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
      }`,
      signal,
      host.evalIdentity(snapshot, ref),
    );
    if (!pos || typeof pos.x !== 'number' || typeof pos.y !== 'number') throw new Error('无法获取元素坐标');
    const identity = host.evalIdentity(snapshot, ref);
    return identity ? framePointToPage(wc, identity, { x: pos.x, y: pos.y }, signal) : { x: pos.x, y: pos.y };
  }
  const runner = snapshot.frames.get(ref) ?? wc;
  const pos = (await bounded(
    runner.executeJavaScriptInIsolatedWorld(999, [
      {
        code: `(() => {
        const e = globalThis.__agentElements?.get(${JSON.stringify(ref)});
        if (!e || !e.isConnected) throw new Error('元素已失效，请重新读取网页');
        e.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
        const r = e.getBoundingClientRect();
        if (!r.width && !r.height) throw new Error('目标元素不可见');
        return { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
      })()`,
      },
    ]),
    signal,
  )) as { x?: number; y?: number } | null;
  if (!pos || typeof pos.x !== 'number' || typeof pos.y !== 'number') throw new Error('无法获取元素坐标');
  const identity = host.evalIdentity(snapshot, ref);
  if (identity) return framePointToPage(wc, identity, { x: pos.x, y: pos.y }, signal);
  if (runner !== wc && typeof runner.url === 'string' && runner.url) {
    try {
      const offset = (await bounded(
        wc.executeJavaScriptInIsolatedWorld(999, [
          {
            code: `(() => {
            const iframes = [...document.querySelectorAll('iframe')];
            const match = iframes.find(f => f.src === ${JSON.stringify(runner.url)}) || iframes.find(f => { try { return f.contentWindow?.location?.href === ${JSON.stringify(runner.url)}; } catch { return false; } });
            if (!match) return { dx: 0, dy: 0 };
            const r = match.getBoundingClientRect();
            return { dx: Math.round(r.left), dy: Math.round(r.top) };
          })()`,
          },
        ]),
        signal,
      )) as { dx?: number; dy?: number } | null;
      if (offset && typeof offset.dx === 'number' && typeof offset.dy === 'number') {
        return { x: pos.x + offset.dx, y: pos.y + offset.dy };
      }
    } catch {}
  }
  return { x: pos.x, y: pos.y };
}

export async function executeBrowserWait(
  host: BrowserToolsHost,
  args: any,
  t: { id: string },
  wc: any,
  protectedTab: boolean,
  signal: AbortSignal,
) {
  if (!args || typeof args !== 'object' || Array.isArray(args)) throw new Error('无效等待参数');
  const selector = typeof args.selector === 'string' && args.selector.trim() ? args.selector.trim() : undefined;
  const text = typeof args.text === 'string' && args.text.trim() ? args.text.trim() : undefined;
  const urlIncludes = typeof args.urlIncludes === 'string' && args.urlIncludes.trim() ? args.urlIncludes.trim() : undefined;
  const state = args.state === undefined ? 'visible' : args.state;
  if (state !== 'visible' && state !== 'hidden') throw new Error('无效等待状态，仅支持 visible 或 hidden');
  const hasCondition = Boolean(selector || text || urlIncludes);
  if (!hasCondition && args.ms === undefined) throw new Error('请至少提供 selector、text、urlIncludes 或 ms 参数');
  if (args.ms !== undefined && (!Number.isFinite(args.ms) || args.ms < 50 || args.ms > (hasCondition ? 15000 : 10000))) {
    throw new Error(hasCondition ? '等待超时 ms 必须在 50~15000 内' : '固定等待 ms 必须在 50~10000 内');
  }
  const timeoutMs = args.ms !== undefined ? Number(args.ms) : 5000;
  if (!hasCondition) {
    await sleepAbortable(timeoutMs, signal);
    const url = wc.getURL();
    return { waited: true, ms: timeoutMs, url: protectedTab ? handoffPageUrl(url) : url };
  }
  const deadline = Date.now() + timeoutMs;
  while (true) {
    signal.throwIfAborted();
    if (wc.isDestroyed() || host.tabs.get(t.id) !== t) throw new Error('标签页已关闭');
    const liveURL = wc.getURL();
    let matched = true;
    if (urlIncludes && !liveURL.includes(urlIncludes)) matched = false;
    if (matched && (selector || text)) {
      let anyVisible = false;
      let anyHasText = false;
      const frames = getFrames(wc);
      for (const frame of frames) {
        let outcome: any;
        try {
          outcome = await bounded(
            frame.runner.executeJavaScriptInIsolatedWorld(999, [
              {
                code: `(() => {
                const findAll = (root, sel) => {
                  const res = [...root.querySelectorAll(sel)];
                  for (const n of root.querySelectorAll('*')) { if (n.shadowRoot) res.push(...findAll(n.shadowRoot, sel)); }
                  return res;
                };
                const hasTextDeep = (root, needle) => {
                  if (((root === document ? document.body?.innerText : root.textContent) || '').includes(needle)) return true;
                  for (const n of root.querySelectorAll('*')) { if (n.shadowRoot && hasTextDeep(n.shadowRoot, needle)) return true; }
                  return false;
                };
                let visible = false;
                if (${JSON.stringify(Boolean(selector))}) {
                  try {
                    const els = findAll(document, ${JSON.stringify(selector ?? '')});
                    visible = els.some(e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden');
                  } catch (err) {
                    return { invalidSelector: err && err.message ? String(err.message) : ${JSON.stringify(selector ?? '')} };
                  }
                }
                const hasText = ${JSON.stringify(Boolean(text))} ? hasTextDeep(document, ${JSON.stringify(text ?? '')}) : false;
                return { visible, hasText };
              })()`,
              },
            ]),
            signal,
          );
        } catch {
          continue;
        }
        if (outcome && typeof outcome === 'object') {
          if (typeof outcome.invalidSelector === 'string') throw new Error(`无效 CSS 选择器: ${outcome.invalidSelector}`);
          if (outcome.visible) anyVisible = true;
          if (outcome.hasText) anyHasText = true;
        } else if (outcome === true) {
          // Backwards-compatible fallback for simple boolean mocks
          anyVisible = true;
          anyHasText = true;
        }
      }
      if (selector && (state === 'visible' ? !anyVisible : anyVisible)) matched = false;
      if (matched && text && !anyHasText) matched = false;
    }
    if (matched) {
      return {
        waited: true,
        url: protectedTab ? handoffPageUrl(liveURL) : liveURL,
        matched: { ...(selector ? { selector, state } : {}), ...(text ? { text } : {}), ...(urlIncludes ? { urlIncludes } : {}) },
      };
    }
    if (Date.now() >= deadline) throw new Error('等待超时：页面未在规定时间内满足条件');
    await sleepAbortable(Math.min(120, Math.max(20, deadline - Date.now())), signal);
  }
}

export async function executeBrowserInput(
  host: BrowserToolsHost,
  name: string,
  args: any,
  t: { id: string; revision: number; title?: string },
  wc: any,
  revision: number,
  currentURL: string,
  authorize: (scope: string, detail: string, options?: { critical?: boolean }) => Promise<void>,
  signal: AbortSignal,
) {
  await authorize('web:' + new URL(currentURL).origin, `${name} ? ${currentURL}`);
  signal.throwIfAborted();
  if (t.revision !== revision || wc.getURL() !== currentURL) throw new Error('页面已变化，请重新读取');
  if (name === 'browser_press') {
    const key = String(args?.key ?? '').trim();
    if (!key) throw Object.assign(new Error('请提供按键名称'), { code: 'INVALID_ARGUMENT', executionStarted: false });
    if (wc.isDestroyed()) throw new Error('目标标签已关闭');
    if (key === 'Enter' || /(?:^|\+)Enter$/i.test(key)) {
      await authorizeCritical(host, '按键提交 (' + key + ')', t, wc, wc, { activeElement: true }, currentURL, revision, authorize, signal);
    }
    if (['Enter', 'Tab', 'Escape', 'ArrowDown', 'ArrowUp', 'Backspace'].includes(key)) {
      wc.sendInputEvent({ type: 'keyDown', keyCode: key });
      wc.sendInputEvent({ type: 'keyUp', keyCode: key });
      return { sent: key };
    }
    await dispatchKeyCombo(wc, key, signal);
    return { sent: key };
  }
  if (name === 'browser_hover') {
    const snapshot = host.snapshots.get(t.id);
    if (!snapshot || snapshot.revision !== revision || typeof args?.ref !== 'string' || !args.ref.startsWith(snapshot.prefix + '-')) {
      throw Object.assign(new Error('元素引用已失效，请重新读取网页'), { code: 'EVAL_STALE_REFERENCE', executionStarted: false });
    }
    const center = await getElementCenter(host, wc, snapshot, args.ref, signal);
    await dispatchMouse(wc, { action: 'move', x: center.x, y: center.y }, signal);
    return { hovered: args.ref, x: center.x, y: center.y };
  }
  if (name === 'browser_mouse') {
    const action = args?.action as MouseAction;
    if (!['move', 'click', 'dblclick', 'rightclick'].includes(action)) throw precheckError('不支持的鼠标动作');
    let x = args?.x;
    let y = args?.y;
    let refRunner: any = wc;
    const hasRef = typeof args?.ref === 'string' && args.ref.trim();
    if (hasRef) {
      const snapshot = host.snapshots.get(t.id);
      if (!snapshot || snapshot.revision !== revision || !args.ref.startsWith(snapshot.prefix + '-')) {
        throw Object.assign(new Error('元素引用已失效，请重新读取网页'), { code: 'EVAL_STALE_REFERENCE', executionStarted: false });
      }
      refRunner = snapshot.frames.get(args.ref) ?? wc;
      const center = await getElementCenter(host, wc, snapshot, args.ref, signal);
      x = center.x;
      y = center.y;
    }
    if (!Number.isFinite(x) || !Number.isFinite(y)) throw precheckError('请提供有效的坐标 (x, y) 或元素 ref');
    if (action === 'click' || action === 'dblclick') {
      await authorizeCritical(
        host,
        '鼠标操作 (' + action + ')',
        t,
        wc,
        refRunner,
        hasRef ? { ref: args.ref } : { point: { x: Number(x), y: Number(y) } },
        currentURL,
        revision,
        authorize,
        signal,
      );
    }
    await dispatchMouse(wc, { action, x: Number(x), y: Number(y) }, signal);
    return { action, x: Number(x), y: Number(y) };
  }
  if (name === 'browser_drag') {
    const snapshot = host.snapshots.get(t.id);
    const resolvePoint = async (refVal: unknown, xVal: unknown, yVal: unknown, label: string) => {
      if (typeof refVal === 'string' && refVal.trim()) {
        if (!snapshot || snapshot.revision !== revision || !refVal.startsWith(snapshot.prefix + '-')) {
          throw Object.assign(new Error(`${label}元素引用已失效，请重新读取网页`), { code: 'EVAL_STALE_REFERENCE', executionStarted: false });
        }
        return getElementCenter(host, wc, snapshot, refVal, signal);
      }
      if (Number.isFinite(xVal) && Number.isFinite(yVal)) return { x: Number(xVal), y: Number(yVal) };
      throw precheckError(`请提供${label}坐标或元素 ref`);
    };
    const from = await resolvePoint(args?.fromRef, args?.fromX, args?.fromY, '起点');
    const to = await resolvePoint(args?.toRef, args?.toX, args?.toY, '终点');
    await authorizeCritical(
      host,
      '拖拽操作 (drag)',
      t,
      wc,
      snapshot?.frames.get(String(args?.toRef ?? args?.fromRef ?? '')) ?? wc,
      typeof args?.toRef === 'string' && args.toRef.trim() ? { ref: args.toRef } : { point: to },
      currentURL,
      revision,
      authorize,
      signal,
    );
    await dispatchDrag(wc, { fromX: from.x, fromY: from.y, toX: to.x, toY: to.y }, signal);
    return { dragged: true, from, to };
  }
  if (name === 'browser_upload_file') {
    const snapshot = host.snapshots.get(t.id);
    if (!snapshot || snapshot.revision !== revision || typeof args?.ref !== 'string' || !args.ref.startsWith(snapshot.prefix + '-')) {
      throw Object.assign(new Error('元素引用已失效，请重新读取网页'), { code: 'EVAL_STALE_REFERENCE', executionStarted: false });
    }
    if (!Array.isArray(args?.paths) || args.paths.length < 1 || args.paths.length > 20) {
      throw precheckError('paths 必须为包含 1 到 20 个本地绝对路径的数组');
    }
    const resolvedPaths: Array<{ path: string; size: number }> = [];
    for (const raw of args.paths) {
      if (typeof raw !== 'string' || !raw.trim()) throw precheckError('文件路径不能为空');
      const trimmed = raw.trim();
      if (!path.isAbsolute(trimmed)) throw precheckError(`必须提供本地绝对路径: ${raw}`);
      const real = await realpath(path.resolve(trimmed)).catch(() => {
        throw precheckError(`文件不存在或不可访问: ${trimmed}`);
      });
      const st = await stat(real).catch(() => {
        throw precheckError(`文件不存在或不可访问: ${real}`);
      });
      if (!st.isFile()) throw precheckError(`目标不是普通文件: ${real}`);
      resolvedPaths.push({ path: real, size: st.size });
    }
    const targetOrigin = new URL(currentURL).origin;
    const pageTitle = wc.getTitle?.() || t.title || currentURL;
    for (const fileItem of resolvedPaths) {
      const kb =
        fileItem.size >= 1024 * 1024
          ? `${(fileItem.size / (1024 * 1024)).toFixed(2)} MiB`
          : fileItem.size >= 1024
            ? `${(fileItem.size / 1024).toFixed(1)} KiB`
            : `${fileItem.size} B`;
      await authorize(
        'file:' + fileItem.path,
        `[关键上传确认] 目标站点: ${targetOrigin}\n页面: ${pageTitle}\n文件: ${path.basename(fileItem.path)} (${kb})\n路径: ${fileItem.path}`,
        { critical: true },
      );
    }
    signal.throwIfAborted();
    if (t.revision !== revision || wc.getURL() !== currentURL) throw precheckError('页面已变化，原确认已失效，请重新读取网页', 'EVAL_STALE_CONTEXT');
    const runner = snapshot.frames.get(args.ref) ?? wc;
    const filePaths = resolvedPaths.map((item) => item.path);
    const backendNodeId = snapshot.backendNodeIds?.get(args.ref);
    if (backendNodeId) {
      await setFileInputFilesByBackendNode(wc, backendNodeId, filePaths, signal, host.evalIdentity(snapshot, args.ref));
    } else {
      await setFileInputFiles(wc, runner, args.ref, filePaths, signal);
    }
    return { uploaded: filePaths.length, ref: args.ref, paths: filePaths };
  }
  if (name === 'browser_scroll') {
    const direction = args.direction ?? 'down';
    if (!['down', 'up', 'left', 'right'].includes(direction)) throw precheckError('不支持的滚动方向');
    const rawPixels = args.pixels === undefined ? (direction === 'up' || direction === 'left' ? -400 : 400) : args.pixels;
    if (!Number.isFinite(rawPixels) || Math.abs(rawPixels) > 10000) throw precheckError('滚动距离必须在 ±10000 内');
    const mag = args.direction ? Math.abs(Number(rawPixels)) : Number(rawPixels);
    const dx = direction === 'left' ? -mag : direction === 'right' ? mag : 0;
    const dy = direction === 'up' ? -mag : direction === 'down' ? (args.direction ? mag : Number(rawPixels)) : 0;
    if (args.ref !== undefined) {
      const snapshot = host.snapshots.get(t.id);
      if (!snapshot || snapshot.revision !== revision || typeof args.ref !== 'string' || !args.ref.startsWith(snapshot.prefix + '-')) {
        throw Object.assign(new Error('元素引用已失效，请重新读取网页'), { code: 'EVAL_STALE_REFERENCE', executionStarted: false });
      }
      const backendNodeId = snapshot.backendNodeIds?.get(args.ref);
      if (backendNodeId) {
        await callOnBackendNode(
          wc,
          backendNodeId,
          `function(){if(!this||!this.isConnected)throw new Error('元素已失效，请重新读取网页');this.scrollBy(${dx},${dy});return true;}`,
          signal,
          host.evalIdentity(snapshot, args.ref),
        );
      } else {
        const runner = snapshot.frames.get(args.ref) ?? wc;
        await bounded(
          runner.executeJavaScriptInIsolatedWorld(999, [
            {
              code: `(() => { const e = globalThis.__agentElements?.get(${JSON.stringify(args.ref)}); if (!e || !e.isConnected) throw new Error('元素已失效，请重新读取网页'); e.scrollBy(${dx}, ${dy}); return true; })()`,
            },
          ]),
          signal,
        );
      }
      return { scrolled: { dx, dy }, ref: args.ref };
    }
    await bounded(wc.executeJavaScriptInIsolatedWorld(999, [{ code: `window.scrollBy(${dx},${dy})` }]), signal);
    return args.direction === undefined && args.pixels !== undefined ? { scrolled: args.pixels } : { scrolled: { dx, dy } };
  }
  if (!['browser_click', 'browser_input', 'browser_select_option'].includes(name)) throw precheckError('未知浏览器工具');
  const snapshot = host.snapshots.get(t.id);
  if (!snapshot || snapshot.revision !== revision || typeof args.ref !== 'string' || !args.ref.startsWith(snapshot.prefix + '-')) {
    throw Object.assign(new Error('元素引用已失效，请重新读取网页'), { code: 'EVAL_STALE_REFERENCE', executionStarted: false });
  }
  const runner = snapshot.frames.get(args.ref) ?? wc;
  const backendNodeId = snapshot.backendNodeIds?.get(args.ref);
  if (name === 'browser_click') {
    await authorizeCritical(host, '点击控件', t, wc, runner, { ref: args.ref }, currentURL, revision, authorize, signal);
  }
  if (name === 'browser_select_option') {
    const hasValue = typeof args.value === 'string';
    const hasLabel = typeof args.label === 'string' && args.label.trim().length > 0;
    if (!hasValue && !hasLabel) throw precheckError('请提供要选中的 option value 或 label');
    const selectBody = `(e) => {
      if(!e||!e.isConnected)throw new Error('元素已失效，请重新读取网页');
      if(!(e instanceof HTMLSelectElement))throw new Error('目标不是 select 下拉框');
      e.scrollIntoView({block:'center'});e.focus();
      const opts=[...e.options];
      let target=null;
      ${hasValue ? `target=opts.find(o=>o.value===${JSON.stringify(args.value)});` : ''}
      ${hasLabel ? `if(!target){const lbl=${JSON.stringify(args.label.trim())};target=opts.find(o=>o.text.trim()===lbl)||opts.find(o=>o.text.trim().toLowerCase()===lbl.toLowerCase());}` : ''}
      if(!target)throw new Error('未找到匹配的下拉选项');
      target.selected=true;e.value=target.value;
      e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));
      return {done:true,selected:{value:target.value,text:target.text}};
    }`;
    const res = backendNodeId
      ? await callOnBackendNode(wc, backendNodeId, `function(){return (${selectBody})(this);}`, signal, host.evalIdentity(snapshot, args.ref))
      : await bounded(
          runner.executeJavaScriptInIsolatedWorld(999, [{ code: `(() => (${selectBody})(globalThis.__agentElements?.get(${JSON.stringify(args.ref)})))()` }]),
          signal,
        );
    const nextUrl = wc.getURL?.() ?? currentURL;
    return { ...(res as Record<string, unknown>), url: nextUrl, title: wc.getTitle?.() ?? t.title ?? '', navigated: nextUrl !== currentURL };
  }
  const actionBody = `(e) => {
    if(!e||!e.isConnected)throw new Error('元素已失效，请重新读取网页');
    e.scrollIntoView({block:'center'});e.focus();
    ${
      name === 'browser_click'
        ? `e.click();`
        : `if(e.type==='file')throw new Error('不支持文件输入');
    if(e.isContentEditable)e.textContent=${JSON.stringify(String(args.text ?? ''))};
    else {if(!(e instanceof HTMLInputElement||e instanceof HTMLTextAreaElement||e instanceof HTMLSelectElement))throw new Error('目标不是输入框');const proto=e instanceof HTMLTextAreaElement?HTMLTextAreaElement.prototype:e instanceof HTMLSelectElement?HTMLSelectElement.prototype:HTMLInputElement.prototype;const setter=Object.getOwnPropertyDescriptor(proto,'value')?.set;if(!setter)throw new Error('目标不是输入框');setter.call(e,${JSON.stringify(String(args.text ?? ''))});}
    e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));`
    }
    return {done:true};
  }`;
  const res = backendNodeId
    ? await callOnBackendNode(wc, backendNodeId, `function(){return (${actionBody})(this);}`, signal, host.evalIdentity(snapshot, args.ref))
    : await bounded(
        runner.executeJavaScriptInIsolatedWorld(999, [{ code: `(() => (${actionBody})(globalThis.__agentElements?.get(${JSON.stringify(args.ref)})))()` }]),
        signal,
      );
  const nextUrl = wc.getURL?.() ?? currentURL;
  return { ...(res as Record<string, unknown>), url: nextUrl, title: wc.getTitle?.() ?? t.title ?? '', navigated: nextUrl !== currentURL };
}
