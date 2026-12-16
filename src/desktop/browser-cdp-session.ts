import type { WebContents } from 'electron';
import { bounded } from './control.js';

export type SendCommand = (method: string, params?: Record<string, unknown>, sessionId?: string) => Promise<any>;
export function sendDebuggerCommand(page: WebContents, method: string, params?: Record<string, unknown>, sessionId?: string): Promise<any> {
  return sessionId ? page.debugger.sendCommand(method, params, sessionId) : page.debugger.sendCommand(method, params);
}
const debuggerLocks = new WeakMap<object, Promise<void>>();

/** Attaches CDP 1.3 transiently for one operation and always detaches on completion or error. */
export async function withDebugger<T>(
  page: WebContents,
  signal: AbortSignal,
  fn: (send: SendCommand) => Promise<T>
): Promise<T> {
  const previous = debuggerLocks.get(page) ?? Promise.resolve();
  let release!: () => void;
  const gate = new Promise<void>(resolve => { release = resolve; });
  const queued = previous.then(() => gate);
  debuggerLocks.set(page, queued);
  await previous;
  try {
  signal.throwIfAborted();
  if (!page.debugger || page.isDevToolsOpened?.() || page.debugger.isAttached?.()) {
    throw Object.assign(new Error('操作需要空闲的调试连接，请关闭开发者工具后重试'), { code: 'CDP_BUSY', executionStarted: false });
  }
  page.debugger.attach('1.3');
  let owned=true;
  const detached=()=>{owned=false;};
  page.debugger.on?.('detach',detached);
  try {
    const send: SendCommand = (method, params, sessionId) => bounded(sendDebuggerCommand(page, method, params, sessionId), signal);
    return await fn(send);
  } finally {
    try {
      if (owned&&page.debugger.isAttached()) page.debugger.detach();
    } catch {
      /* Page may have closed. */
    }
    page.debugger.removeListener?.('detach',detached);
  }
  } finally {
    release();
    if (debuggerLocks.get(page) === queued) debuggerLocks.delete(page);
  }
}

