import { randomUUID } from 'node:crypto';
import type { WebContents } from 'electron';
import { bounded } from './control.js';
import { connectEvalContexts, type EvalFrameIdentity } from './browser-eval-context.js';

export type MouseAction = 'move' | 'click' | 'dblclick' | 'rightclick';

import { withDebugger, type SendCommand } from './browser-cdp-session.js';
export { withDebugger, sendDebuggerCommand, type SendCommand } from './browser-cdp-session.js';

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
  equal: { key: '=', code: 'Equal', keyCode: 187 },
  '=': { key: '=', code: 'Equal', keyCode: 187 },
  plus: { key: '+', code: 'Equal', keyCode: 187 },
  '+': { key: '+', code: 'Equal', keyCode: 187 },
  minus: { key: '-', code: 'Minus', keyCode: 189 },
  '-': { key: '-', code: 'Minus', keyCode: 189 },
  bracketleft: { key: '[', code: 'BracketLeft', keyCode: 219 },
  '[': { key: '[', code: 'BracketLeft', keyCode: 219 },
  bracketright: { key: ']', code: 'BracketRight', keyCode: 221 },
  ']': { key: ']', code: 'BracketRight', keyCode: 221 },
  slash: { key: '/', code: 'Slash', keyCode: 191 },
  '/': { key: '/', code: 'Slash', keyCode: 191 },
  backslash: { key: '\\', code: 'Backslash', keyCode: 220 },
  '\\': { key: '\\', code: 'Backslash', keyCode: 220 },
  period: { key: '.', code: 'Period', keyCode: 190 },
  '.': { key: '.', code: 'Period', keyCode: 190 },
  comma: { key: ',', code: 'Comma', keyCode: 188 },
  ',': { key: ',', code: 'Comma', keyCode: 188 },
  semicolon: { key: ';', code: 'Semicolon', keyCode: 186 },
  ';': { key: ';', code: 'Semicolon', keyCode: 186 },
  quote: { key: "'", code: 'Quote', keyCode: 222 },
  "'": { key: "'", code: 'Quote', keyCode: 222 },
  backquote: { key: '`', code: 'Backquote', keyCode: 192 },
  '`': { key: '`', code: 'Backquote', keyCode: 192 },
};

function keyPrecheckError(message: string) {
  return Object.assign(new Error(message), { code: 'INVALID_ARGUMENT', executionStarted: false });
}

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
  const trimmed = String(combo ?? '').trim();
  if (!trimmed) throw keyPrecheckError('请提供按键名称');
  let parts: string[];
  if (trimmed === '+') {
    parts = ['+'];
  } else if (trimmed.endsWith('++')) {
    parts = [...trimmed.slice(0, -2).split('+').map((p) => p.trim()).filter(Boolean), '+'];
  } else {
    parts = trimmed.split('+').map((p) => p.trim()).filter(Boolean);
  }
  if (!parts.length) throw keyPrecheckError('请提供按键名称');
  let modifiers = 0;
  let mainPart = '';
  for (const part of parts) {
    const lower = part.toLowerCase();
    if (lower in MODIFIER_BITS) {
      modifiers |= MODIFIER_BITS[lower];
    } else if (!mainPart) {
      mainPart = part;
    } else {
      throw keyPrecheckError(`不支持的组合键格式: ${combo}`);
    }
  }
  if (!mainPart) throw keyPrecheckError(`组合键缺少主键: ${combo}`);
  const special = SPECIAL_KEYS[mainPart.toLowerCase()];
  if (special) return { modifiers, ...special };
  if (/^[a-zA-Z]$/.test(mainPart)) {
    const upper = mainPart.toUpperCase();
    return { modifiers, key: modifiers & 8 ? upper : mainPart.toLowerCase(), code: `Key${upper}`, keyCode: upper.charCodeAt(0) };
  }
  if (/^[0-9]$/.test(mainPart)) {
    return { modifiers, key: mainPart, code: `Digit${mainPart}`, keyCode: mainPart.charCodeAt(0) };
  }
  throw keyPrecheckError(`不支持的按键: ${combo}`);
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

export interface AXElementItem {
  ref: string;
  role: string;
  name: string;
  value?: string;
  backendNodeId: number;
}

export interface AXSnapshotResult {
  text: string;
  elements: AXElementItem[];
  backendNodeIds: Map<string, number>;
  boxes: Array<{ ref: string; x: number; y: number; width: number; height: number }>;
}

const AX_INTERACTIVE_ROLES = new Set([
  'button', 'link', 'textbox', 'searchbox', 'checkbox', 'radio', 'combobox',
  'listbox', 'option', 'tab', 'menuitem', 'menuitemcheckbox', 'menuitemradio',
  'switch', 'slider', 'spinbutton', 'treeitem',
]);

const AX_STRUCTURAL_ROLES = new Set([
  'RootWebArea', 'WebArea', 'heading', 'table', 'grid', 'treegrid',
  'row', 'columnheader', 'rowheader', 'cell', 'gridcell', 'list', 'listitem',
  'navigation', 'main', 'region', 'dialog', 'alertdialog', 'form', 'banner', 'article',
]);

function axPropValue(node: any, propName: string): unknown {
  if (!Array.isArray(node?.properties)) return undefined;
  const hit = node.properties.find((p: any) => p?.name === propName);
  return hit?.value?.value;
}

/** Captures the browser's live Accessibility Tree via CDP and assigns stable backendNodeId refs. */
export async function captureAXSnapshot(
  page: WebContents,
  signal: AbortSignal,
  options: { prefix: string; maxElements?: number; maxChars?: number; protectedTab?: boolean; identity?: EvalFrameIdentity }
): Promise<AXSnapshotResult> {
  const maxElements = options.maxElements ?? 200;
  const maxChars = options.maxChars ?? 24000;
  const protectedTab = Boolean(options.protectedTab);

  return withDebugger(page, signal, async (rawSend) => {
    const connection = options.identity ? await connectEvalContexts(page, rawSend) : undefined;
    try {
    const context = options.identity ? (await connection!.forDocument(options.identity)).main : undefined;
    const send: SendCommand = (method, params) => rawSend(method, params, context?.sessionId);
    await send('Accessibility.enable');
    const res = await send('Accessibility.getFullAXTree', context ? {frameId:context.frameId} : undefined);
    const rawNodes: any[] = Array.isArray(res?.nodes) ? res.nodes : [];
    const byId = new Map<string, any>();
    for (const n of rawNodes) {
      if (n && typeof n.nodeId === 'string') byId.set(n.nodeId, n);
    }

    const elements: AXElementItem[] = [];
    const backendNodeIds = new Map<string, number>();
    const boxes: Array<{ ref: string; x: number; y: number; width: number; height: number }> = [];
    const lines: string[] = [];
    let totalLen = 0;

    const visit = async (nodeId: string, depth: number, ancestorLabel = '') => {
      if (totalLen >= maxChars) return;
      const node = byId.get(nodeId);
      if (!node) return;

      const role = String(node.role?.value ?? '');
      const name = String(node.name?.value ?? '').replace(/\s+/g, ' ').trim();
      const rawVal = node.value?.value !== undefined ? String(node.value.value) : '';
      const isHidden = Boolean(node.ignored) || Boolean(axPropValue(node, 'hidden'));
      const isPassword = Boolean(axPropValue(node, 'protected')) || role === 'textbox' && /password|密码/i.test(name);
      const value = (protectedTab && (role === 'textbox' || role === 'searchbox')) || isPassword
        ? (rawVal ? '[redacted]' : '')
        : rawVal.replace(/\s+/g, ' ').trim().slice(0, 120);

      let emittedLabel = '';
      if (!isHidden) {
        let refTag = '';
        const backendId = typeof node.backendDOMNodeId === 'number' ? node.backendDOMNodeId : 0;
        if (AX_INTERACTIVE_ROLES.has(role) && backendId > 0 && elements.length < maxElements) {
          const ref = `${options.prefix}-ax-${elements.length + 1}`;
          elements.push({ ref, role, name: name.slice(0, 120), ...(value ? { value } : {}), backendNodeId: backendId });
          backendNodeIds.set(ref, backendId);
          refTag = ` [ref=${ref}]`;
          if (boxes.length < 120) {
            try {
              const boxRes = await send('DOM.getBoxModel', { backendNodeId: backendId });
              const quad = boxRes?.model?.border;
              if (Array.isArray(quad) && quad.length >= 8) {
                const x = Math.round(Math.min(quad[0], quad[2], quad[4], quad[6]));
                const y = Math.round(Math.min(quad[1], quad[3], quad[5], quad[7]));
                const maxX = Math.round(Math.max(quad[0], quad[2], quad[4], quad[6]));
                const maxY = Math.round(Math.max(quad[1], quad[3], quad[5], quad[7]));
                if (maxX > x && maxY > y) boxes.push({ ref, x, y, width: maxX - x, height: maxY - y });
              }
            } catch {
              /* Non-rendered or zero-box element. */
            }
          }
        }

        const isRedundantStaticText =
          role === 'StaticText' && Boolean(ancestorLabel) && Boolean(name) && ancestorLabel.includes(name);
        const shouldEmit =
          Boolean(refTag) ||
          AX_STRUCTURAL_ROLES.has(role) ||
          (role === 'StaticText' && name.length > 0 && depth > 0 && !isRedundantStaticText);

        if (shouldEmit && (name || value || refTag || role === 'table' || role === 'grid' || role === 'row')) {
          const indent = '  '.repeat(Math.min(depth, 10));
          const attrs: string[] = [];
          const level = axPropValue(node, 'level');
          if (typeof level === 'number') attrs.push(`level=${level}`);
          const checked = axPropValue(node, 'checked');
          if (checked === 'true' || checked === true) attrs.push('checked');
          const selected = axPropValue(node, 'selected');
          if (selected === true) attrs.push('selected');
          const expanded = axPropValue(node, 'expanded');
          if (typeof expanded === 'boolean') attrs.push(expanded ? 'expanded' : 'collapsed');
          if (value) attrs.push(`value=${JSON.stringify(value)}`);

          const labelPart = name ? ` ${JSON.stringify(name.slice(0, 180))}` : '';
          const attrPart = attrs.length ? ` [${attrs.join(', ')}]` : '';
          const line = `${indent}- ${role}${labelPart}${attrPart}${refTag}`;
          lines.push(line);
          totalLen += line.length + 1;
          if (role !== 'RootWebArea' && role !== 'WebArea' && name) {
            emittedLabel = name;
          }
        }
      }

      const childIds: string[] = Array.isArray(node.childIds) ? node.childIds : [];
      const nextDepth = isHidden ? depth : (AX_STRUCTURAL_ROLES.has(role) || AX_INTERACTIVE_ROLES.has(role) ? depth + 1 : depth);
      const nextAncestor = emittedLabel || ancestorLabel;
      for (const cid of childIds) {
        if (totalLen >= maxChars) break;
        await visit(cid, nextDepth, nextAncestor);
      }
    };

    const root = rawNodes.find((n) => n?.role?.value === 'RootWebArea') ?? rawNodes[0];
    if (root?.nodeId) await visit(root.nodeId, 0);

    return {
      text: lines.join('\n').slice(0, maxChars),
      elements,
      backendNodeIds,
      boxes,
    };
    } finally { connection?.dispose(); }
  });
}

/** Resolves a backendDOMNodeId via CDP and invokes a synchronous/async function on the live DOM element. */
async function withFrameDebugger<T>(page:WebContents,signal:AbortSignal,identity:EvalFrameIdentity|undefined,fn:(send:SendCommand)=>Promise<T>):Promise<T>{
  return withDebugger(page,signal,async rawSend=>{
    const connection=identity?await connectEvalContexts(page,rawSend):undefined;
    try{
      const context=identity?(await connection!.forDocument(identity)).main:undefined;
      return await fn((method,params)=>rawSend(method,params,context?.sessionId));
    }finally{connection?.dispose();}
  });
}

export async function callOnBackendNode<T>(
  page: WebContents,
  backendNodeId: number,
  functionDeclaration: string,
  signal: AbortSignal,
  identity?: EvalFrameIdentity
): Promise<T> {
  return withFrameDebugger(page, signal, identity, async (send) => {
    const resolved = await send('DOM.resolveNode', { backendNodeId });
    const objectId = resolved?.object?.objectId;
    if (!objectId) throw new Error('元素已失效，请重新读取网页');
    try {
      const callRes = await send('Runtime.callFunctionOn', {
        objectId,
        functionDeclaration,
        returnByValue: true,
        awaitPromise: true,
      });
      if (callRes?.exceptionDetails) {
        const msg = callRes.exceptionDetails.exception?.description || callRes.exceptionDetails.text || '页面元素操作失败';
        throw new Error(String(msg).replace(/^Error:\s*/i, '').split('\n')[0]);
      }
      return callRes?.result?.value as T;
    } finally {
      try {
        await send('Runtime.releaseObject', { objectId });
      } catch {
        /* Ignore release failure. */
      }
    }
  });
}

/** Uploads local files directly to a file input identified by CDP backendDOMNodeId. */
export async function setFileInputFilesByBackendNode(
  page: WebContents,
  backendNodeId: number,
  files: string[],
  signal: AbortSignal,
  identity?: EvalFrameIdentity
): Promise<void> {
  await withFrameDebugger(page, signal, identity, async (send) => {
    await send('DOM.setFileInputFiles', { backendNodeId, files });
  });
}
