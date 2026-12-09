import { randomUUID } from 'node:crypto';
import type { WebContents } from 'electron';
import { bounded } from './control.js';

export type MouseAction = 'move' | 'click' | 'dblclick' | 'rightclick';

type SendCommand = (method: string, params?: Record<string, unknown>) => Promise<any>;

/** Attaches CDP 1.3 transiently for one operation and always detaches on completion or error. */
export async function withDebugger<T>(
  page: WebContents,
  signal: AbortSignal,
  fn: (send: SendCommand) => Promise<T>
): Promise<T> {
  signal.throwIfAborted();
  if (page.isDevToolsOpened?.() || page.debugger?.isAttached?.()) {
    throw new Error('操作需要空闲的调试连接，请关闭开发者工具后重试');
  }
  page.debugger.attach('1.3');
  try {
    const send: SendCommand = (method, params) => bounded(page.debugger.sendCommand(method, params), signal);
    return await fn(send);
  } finally {
    try {
      if (page.debugger.isAttached()) page.debugger.detach();
    } catch {
      /* Page may have closed. */
    }
  }
}

export async function dispatchMouse(
  page: WebContents,
  options: { action: MouseAction; x: number; y: number },
  signal: AbortSignal
) {
  const { action, x, y } = options;
  if (!Number.isFinite(x) || !Number.isFinite(y)) throw new Error('无效的鼠标坐标');
  await withDebugger(page, signal, async (send) => {
    await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y });
    if (action === 'move') return;
    const button = action === 'rightclick' ? 'right' : 'left';
    const buttons = action === 'rightclick' ? 2 : 1;
    await send('Input.dispatchMouseEvent', { type: 'mousePressed', x, y, button, buttons, clickCount: 1 });
    await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x, y, button, buttons: 0, clickCount: 1 });
    if (action === 'dblclick') {
      await send('Input.dispatchMouseEvent', { type: 'mousePressed', x, y, button: 'left', buttons: 1, clickCount: 2 });
      await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x, y, button: 'left', buttons: 0, clickCount: 2 });
    }
  });
}

export async function dispatchDrag(
  page: WebContents,
  options: { fromX: number; fromY: number; toX: number; toY: number },
  signal: AbortSignal
) {
  const { fromX, fromY, toX, toY } = options;
  if (![fromX, fromY, toX, toY].every(Number.isFinite)) throw new Error('无效的拖拽坐标');
  await withDebugger(page, signal, async (send) => {
    await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: fromX, y: fromY });
    await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: fromX, y: fromY, button: 'left', buttons: 1, clickCount: 1 });
    const steps = 6;
    for (let i = 1; i <= steps; i++) {
      signal.throwIfAborted();
      const x = Math.round(fromX + ((toX - fromX) * i) / steps);
      const y = Math.round(fromY + ((toY - fromY) * i) / steps);
      await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y, button: 'left', buttons: 1 });
    }
    await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: toX, y: toY, button: 'left', buttons: 0, clickCount: 1 });
  });
}

const SPECIAL_KEYS: Record<string, { key: string; code: string; keyCode: number }> = {
  enter: { key: 'Enter', code: 'Enter', keyCode: 13 },
  tab: { key: 'Tab', code: 'Tab', keyCode: 9 },
  escape: { key: 'Escape', code: 'Escape', keyCode: 27 },
  backspace: { key: 'Backspace', code: 'Backspace', keyCode: 8 },
  delete: { key: 'Delete', code: 'Delete', keyCode: 46 },
  arrowup: { key: 'ArrowUp', code: 'ArrowUp', keyCode: 38 },
  arrowdown: { key: 'ArrowDown', code: 'ArrowDown', keyCode: 40 },
  arrowleft: { key: 'ArrowLeft', code: 'ArrowLeft', keyCode: 37 },
  arrowright: { key: 'ArrowRight', code: 'ArrowRight', keyCode: 39 },
  home: { key: 'Home', code: 'Home', keyCode: 36 },
  end: { key: 'End', code: 'End', keyCode: 35 },
  pageup: { key: 'PageUp', code: 'PageUp', keyCode: 33 },
  pagedown: { key: 'PageDown', code: 'PageDown', keyCode: 34 },
  space: { key: ' ', code: 'Space', keyCode: 32 },
};

const MODIFIER_BITS: Record<string, number> = {
  alt: 1,
  control: 2,
  ctrl: 2,
  meta: 4,
  command: 4,
  cmd: 4,
  win: 4,
  shift: 8,
};

export function parseKeyCombo(combo: string): { modifiers: number; key: string; code: string; keyCode: number } {
  const parts = String(combo ?? '').split('+').map((p) => p.trim()).filter(Boolean);
  if (!parts.length) throw new Error('请提供按键名称');
  let modifiers = 0;
  let mainPart = '';
  for (const part of parts) {
    const lower = part.toLowerCase();
    if (lower in MODIFIER_BITS) {
      modifiers |= MODIFIER_BITS[lower];
    } else if (!mainPart) {
      mainPart = part;
    } else {
      throw new Error(`不支持的组合键格式: ${combo}`);
    }
  }
  if (!mainPart) throw new Error(`组合键缺少主键: ${combo}`);
  const special = SPECIAL_KEYS[mainPart.toLowerCase()];
  if (special) return { modifiers, ...special };
  if (/^[a-zA-Z]$/.test(mainPart)) {
    const upper = mainPart.toUpperCase();
    return { modifiers, key: modifiers & 8 ? upper : mainPart.toLowerCase(), code: `Key${upper}`, keyCode: upper.charCodeAt(0) };
  }
  if (/^[0-9]$/.test(mainPart)) {
    return { modifiers, key: mainPart, code: `Digit${mainPart}`, keyCode: mainPart.charCodeAt(0) };
  }
  throw new Error(`不支持的按键: ${combo}`);
}

export async function dispatchKeyCombo(page: WebContents, combo: string, signal: AbortSignal) {
  const parsed = parseKeyCombo(combo);
  await withDebugger(page, signal, async (send) => {
    await send('Input.dispatchKeyEvent', {
      type: 'rawKeyDown',
      modifiers: parsed.modifiers,
      key: parsed.key,
      code: parsed.code,
      windowsVirtualKeyCode: parsed.keyCode,
    });
    await send('Input.dispatchKeyEvent', {
      type: 'keyUp',
      modifiers: parsed.modifiers,
      key: parsed.key,
      code: parsed.code,
      windowsVirtualKeyCode: parsed.keyCode,
    });
  });
}

function collectDocumentRoots(node: any, out: number[]) {
  if (!node || typeof node !== 'object') return;
  if (typeof node.nodeId === 'number') out.push(node.nodeId);
  if (node.contentDocument) collectDocumentRoots(node.contentDocument, out);
  if (Array.isArray(node.shadowRoots)) {
    for (const sr of node.shadowRoots) collectDocumentRoots(sr, out);
  }
  if (Array.isArray(node.children)) {
    for (const child of node.children) collectDocumentRoots(child, out);
  }
}

export async function setFileInputFiles(
  page: WebContents,
  runner: any,
  ref: string,
  files: string[],
  signal: AbortSignal
) {
  const token = randomUUID();
  await bounded(
    runner.executeJavaScriptInIsolatedWorld(999, [{
      code: `(() => {
        const e = globalThis.__agentElements?.get(${JSON.stringify(ref)});
        if (!e || !e.isConnected) throw new Error('元素已失效，请重新读取网页');
        if (!(e instanceof HTMLInputElement) || e.type !== 'file') throw new Error('目标不是文件上传输入框 (<input type="file">)');
        e.scrollIntoView({ block: 'center' });
        e.setAttribute('data-dv-file-target', ${JSON.stringify(token)});
        return true;
      })()`,
    }]),
    signal
  );

  try {
    await withDebugger(page, signal, async (send) => {
      const { root } = await send('DOM.getDocument', { depth: -1, pierce: true });
      const roots: number[] = [];
      collectDocumentRoots(root, roots);
      let nodeId = 0;
      const selector = `[data-dv-file-target="${token}"]`;
      for (const rootId of roots) {
        try {
          const found = await send('DOM.querySelector', { nodeId: rootId, selector });
          if (found && typeof found.nodeId === 'number' && found.nodeId > 0) {
            nodeId = found.nodeId;
            break;
          }
        } catch {
          /* Try next document/shadow root. */
        }
      }
      if (!nodeId) throw new Error('未能定位文件上传输入框节点');
      await send('DOM.setFileInputFiles', { nodeId, files });
    });
  } finally {
    try {
      await runner.executeJavaScriptInIsolatedWorld(999, [{
        code: `(() => {
          const e = globalThis.__agentElements?.get(${JSON.stringify(ref)});
          if (e && e.removeAttribute) e.removeAttribute('data-dv-file-target');
        })()`,
      }]);
    } catch {
      /* Ignore cleanup failure if page navigated. */
    }
  }
}
