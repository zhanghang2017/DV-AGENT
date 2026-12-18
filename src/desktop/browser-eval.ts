import { randomUUID } from 'node:crypto';
import path from 'node:path';
import type { WebContents } from 'electron';
import { bounded } from './control.js';
import { withDebugger, sendDebuggerCommand } from './browser-cdp-session.js';
import type { SendCommand } from './browser-cdp-session.js';
import { connectEvalContexts, type EvalContext, type EvalFrameIdentity } from './browser-eval-context.js';
import { classifyBrowserEvalScript, parseBrowserScript, type EvalFormat, type ParsedScript } from './script-safety.js';

export const MAX_EVAL_FILE_BYTES = 32 * 1024 * 1024;
export const MAX_EVAL_TOTAL_FILE_BYTES = 64 * 1024 * 1024;
const FILE_CHUNK_BYTES = 512 * 1024;

export interface EvalSnapshot {
  revision: number;
  prefix: string;
  frames: Map<string, any>;
  backendNodeIds?: Map<string, number>;
  documents?: Map<string, EvalFrameIdentity>;
}
interface ElementBinding { name: string; ref: string; backendNodeId?: number }
export type EvalFileSource = { type: 'file'; path: string } | { type: 'attachment'; id: string };
export interface EvalFileBinding { name: string; source: EvalFileSource }
export interface ResolvedEvalFile { name: string; filename: string; mimeType: string; bytes: Buffer }
export interface PreparedEval {
  script: ParsedScript;
  args: Record<string, unknown>;
  timeoutMs: number;
  identity?: EvalFrameIdentity;
  bindings: ElementBinding[];
  fileBindings: EvalFileBinding[];
  single: boolean;
  safety: ReturnType<typeof classifyBrowserEvalScript>;
}

export function evalError(code: string, message: string, executionStarted = false, extra = {}) {
  return Object.assign(new Error(message), { code, executionStarted, ...extra });
}

export function prepareBrowserEval(input: any, revision: number, snapshot?: EvalSnapshot): PreparedEval {
  const invalid = (message: string): never => { throw evalError('EVAL_INVALID_ARGUMENT', `无效 JavaScript 参数: ${message}`); };
  if (!input || typeof input !== 'object' || Array.isArray(input)) invalid('需要对象');
  const allowed = new Set(['script', 'format', 'args', 'ref', 'refs', 'files', 'tabId', 'frameId', 'timeoutMs']);
  if (Object.keys(input).some(key => !allowed.has(key))) invalid('存在未知字段');
  if (typeof input.script !== 'string' || !input.script.trim() || input.script.length > 20000) invalid('script 必须为 1～20000 字符');
  const format = input.format ?? 'auto';
  if (!['auto', 'expression', 'body', 'function'].includes(format)) invalid('format 不受支持');
  const script = parseBrowserScript(input.script.trim(), format as EvalFormat);
  const timeoutMs = input.timeoutMs ?? 10000;
  if (!Number.isInteger(timeoutMs) || timeoutMs < 500 || timeoutMs > 30000) invalid('timeoutMs 必须为 500～30000 毫秒的整数');
  const args = input.args ?? {};
  if (!args || typeof args !== 'object' || Array.isArray(args)) invalid('args 必须为 JSON 对象');
  try { if (Buffer.byteLength(JSON.stringify(args)) > 65536) invalid('args 不能超过 64 KiB'); } catch { invalid('args 必须为有界 JSON 对象'); }
  for (const key of ['ref', 'tabId', 'frameId']) if (input[key] !== undefined && (typeof input[key] !== 'string' || !input[key].trim())) invalid(`${key} 需要非空字符串`);
  if (input.ref !== undefined && input.refs !== undefined) invalid('ref 与 refs 互斥');
  if (input.refs !== undefined && (!input.refs || typeof input.refs !== 'object' || Array.isArray(input.refs) || !Object.keys(input.refs).length || Object.keys(input.refs).length > 20 || Object.values(input.refs).some(v => typeof v !== 'string' || !v.trim()))) invalid('refs 需要 1～20 个命名元素引用');
  const fileBindings: EvalFileBinding[] = [];
  if (input.files !== undefined) {
    if (!input.files || typeof input.files !== 'object' || Array.isArray(input.files)) invalid('files 必须为命名文件映射对象');
    const fileEntries = Object.entries(input.files);
    if (!fileEntries.length || fileEntries.length > 20) invalid('files 需要 1～20 个命名文件');
    for (const [name, raw] of fileEntries) {
      if (!name.trim()) invalid('files 键名不能为空');
      if (typeof raw === 'string') {
        const trimmed = raw.trim();
        if (!trimmed || trimmed.includes('\0') || !path.isAbsolute(trimmed)) invalid(`files.${name} 必须为本地绝对路径`);
        fileBindings.push({ name, source: { type: 'file', path: trimmed } });
      } else if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
        const rec = raw as Record<string, unknown>;
        const keys = Object.keys(rec);
        if (rec.type === 'file' && typeof rec.path === 'string' && keys.every(k => k === 'type' || k === 'path')) {
          const trimmed = rec.path.trim();
          if (!trimmed || trimmed.includes('\0') || !path.isAbsolute(trimmed)) invalid(`files.${name}.path 必须为本地绝对路径`);
          fileBindings.push({ name, source: { type: 'file', path: trimmed } });
        } else if (rec.type === 'attachment' && typeof rec.id === 'string' && /^[a-f0-9-]{36}$/.test(rec.id) && keys.every(k => k === 'type' || k === 'id')) {
          fileBindings.push({ name, source: { type: 'attachment', id: rec.id } });
        } else {
          invalid(`files.${name} 仅支持本地绝对路径、{type:"file",path} 或 {type:"attachment",id}`);
        }
      } else {
        invalid(`files.${name} 仅支持本地绝对路径、{type:"file",path} 或 {type:"attachment",id}`);
      }
    }
  }
  const entries: Array<[string, string]> = input.ref !== undefined ? [['el', input.ref]] : Object.entries(input.refs ?? {}) as Array<[string, string]>;
  let identity: EvalFrameIdentity | undefined;
  const bindings: ElementBinding[] = [];
  if (entries.length || input.frameId !== undefined) {
    if (!snapshot || snapshot.revision !== revision || !snapshot.documents?.size) throw evalError('EVAL_STALE_REFERENCE', '元素或 frame 引用已失效，请重新读取网页');
    for (const [name, ref] of entries) {
      const backendNodeId = snapshot.backendNodeIds?.get(ref);
      const runner = snapshot.frames.get(ref);
      if (!ref.startsWith(snapshot.prefix + '-') || (!backendNodeId && !runner)) throw evalError('EVAL_STALE_REFERENCE', '元素引用已失效，请重新读取网页');
      const document = runner ? [...snapshot.documents!.values()].find(d => d.runner === runner) : snapshot.documents!.get('f0');
      if (!document || identity && identity.token !== document.token) throw evalError('EVAL_CROSS_FRAME', '不能混传不同 frame 的元素引用');
      identity = document;
      bindings.push({ name, ref, backendNodeId });
    }
    if (input.frameId !== undefined) {
      const explicit = snapshot.documents!.get(input.frameId);
      if (!explicit || identity && explicit.token !== identity.token) throw evalError('EVAL_CROSS_FRAME', 'frameId 与引用不匹配或已失效，请重新读取网页');
      identity = explicit;
    }
  }
  return { script, args, timeoutMs, identity, bindings, fileBindings, single: input.ref !== undefined, safety: classifyBrowserEvalScript(script) };
}

/** Serialize inspector descriptors on the host: never invoke page getters or toJSON. */
async function serializeRemote(remote: any, send: SendCommand, sessionId?: string) {
  let nodes = 0, remaining = 44000, truncated = false;
  const ancestors: string[] = [];
  const text = (value: unknown) => {
    const raw = String(value ?? '');
    const limit = Math.max(0, Math.min(4000, Math.floor(remaining / 6)));
    const out = raw.slice(0, limit);
    remaining -= Buffer.byteLength(JSON.stringify(out));
    if (out.length !== raw.length) truncated = true;
    return out;
  };
  async function visit(value: any, depth: number): Promise<any> {
    if (++nodes > 500 || remaining < 128 || depth > 8) { truncated = true; return '[Truncated]'; }
    if (value?.type === 'undefined') return '[Undefined]';
    if (value?.unserializableValue) return text(value.unserializableValue);
    if (!value?.objectId) return typeof value?.value === 'string' ? text(value.value) : value?.value ?? null;
    for (const objectId of ancestors) {
      if (objectId === value.objectId) return '[Circular]';
      const same = await send('Runtime.callFunctionOn', {objectId:value.objectId,functionDeclaration:'function(other){return this===other}',arguments:[{objectId}],returnByValue:true},sessionId);
      if(same.result?.value===true)return '[Circular]';
    }
    ancestors.push(value.objectId);
    try {
      if (value.subtype === 'node') {
        const { node } = await send('DOM.describeNode', { objectId: value.objectId, depth: 1 }, sessionId);
        const attributes = node?.attributes ?? [];
        const attribute = (key: string) => { const i = attributes.indexOf(key); return i < 0 ? '' : text(attributes[i + 1]); };
        return { tag: text(node?.localName ?? node?.nodeName), id: attribute('id'), className: attribute('class'), textPreview: text(node?.nodeValue || (node?.children??[]).slice(0,10).map((child:any)=>String(child.nodeValue??'').slice(0,100)).join('')) };
      }
      if (value.subtype === 'error') return { name: text(value.className ?? 'Error'), message: text(value.description?.split('\n')[0]), stack: text(value.description) };
      if(value.subtype==='date'){
        const date=new Date(value.description);
        return text(Number.isNaN(date.getTime())?value.description:date.toISOString());
      }
      if (value.subtype === 'regexp' || value.type === 'function' || value.subtype === 'proxy') return text(value.description ?? `[${value.subtype}]`);
      const properties = await send('Runtime.getProperties', { objectId: value.objectId, ownProperties: true, generatePreview: false }, sessionId);
      if (['map', 'set'].includes(value.subtype)) {
        const entries = properties.internalProperties?.find((p: any) => p.name === '[[Entries]]')?.value;
        return { type: value.subtype, entries: entries ? await visit(entries, depth + 1) : [] };
      }
      const descriptors = (properties.result ?? []).filter((p: any) => p.enumerable && typeof p.name === 'string');
      const array = value.subtype === 'array' || ['NodeList','HTMLCollection'].includes(value.className);
      const out: any = array ? [] : Object.create(null);
      if(array){
        const length=properties.result?.find((p:any)=>p.name==='length')?.value?.value;
        if(Number.isSafeInteger(length)&&length>=0){out.length=Math.min(length,100);if(length>100)truncated=true;}
      }
      for (const p of descriptors.slice(0, 100)) {
        if (remaining < 128 || nodes >= 500) { truncated = true; break; }
        if (array && !/^\d+$/.test(p.name)) continue;
        if (array && Number(p.name)>=100){truncated=true;continue;}
        const child = p.value ? await visit(p.value, depth + 1) : '[Getter]';
        if (array) out[Number(p.name)]=child;
        else out[text(p.name)] = child;
      }
      if (descriptors.length > 100) truncated = true;
      return out;
    } finally { ancestors.pop(); }
  }
  return { value: await visit(remote, 0), ...(truncated ? { truncated: true } : {}) };
}

interface PendingExecution { uniqueId: string; done: boolean }
export class BrowserEvalService {
  private pending = new WeakMap<object, PendingExecution>();

  async execute(
    page: WebContents,
    prepared: PreparedEval,
    target: { tabId: string; revision: number; url: string; check: () => boolean },
    signal: AbortSignal,
    resolvedFiles: ResolvedEvalFile[] = [],
  ) {
    const executionId = randomUUID();
    const startedAt = Date.now();
    let executionStarted = false;
    try {
      return await withDebugger(page, signal, async send => {
        const connection = await connectEvalContexts(page, send);
        const group = `dv-eval-${executionId}`;
        let context: EvalContext | undefined;
        const logs: Array<{ level: string; text: string }> = [];
        const consoleListener = (_event: unknown, method: string, params: any, sessionId?: string) => {
          if (method !== 'Runtime.consoleAPICalled' || !context || sessionId !== context.sessionId || params.executionContextId !== context.id || logs.length >= 20) return;
          const entry={ level: String(params.type).slice(0, 20), text: (params.args ?? []).slice(0, 5).map((a: any) => String(a.value ?? a.unserializableValue ?? a.description ?? a.type).slice(0, 300)).join(' ').slice(0, 800) };
          if(Buffer.byteLength(JSON.stringify(logs))+Buffer.byteLength(JSON.stringify(entry))<12000)logs.push(entry);
        };
        page.debugger.on('message', consoleListener);
        try {
          const blocked=this.pending.get(page);
          if(blocked&&!blocked.done&&connection.contexts.some(c=>c.uniqueId===blocked.uniqueId))throw evalError('EVAL_BUSY','上次脚本尚未确认结束，请等待或重新加载目标文档');
          const document = prepared.identity ? await connection.forDocument(prepared.identity) : undefined;
          context = document?.main ?? await connection.main();
          const callArgs: any[] = [{ value: prepared.args }];
          for (const binding of prepared.bindings) {
            let backendNodeId = binding.backendNodeId;
            if (!backendNodeId) {
              const element = await send('Runtime.evaluate', { expression: `globalThis.__agentElements?.get(${JSON.stringify(binding.ref)})`, uniqueContextId: document!.isolated.uniqueId, objectGroup: group }, context.sessionId);
              if (!element.result?.objectId) throw evalError('EVAL_STALE_REFERENCE', '元素引用已失效，请重新读取网页');
              const described = await send('DOM.describeNode', { objectId: element.result.objectId }, context.sessionId);
              backendNodeId = described.node?.backendNodeId;
            }
            const resolved = await send('DOM.resolveNode', { backendNodeId, executionContextId: context.id, objectGroup: group }, context.sessionId);
            const objectId = resolved.object?.objectId;
            if (!objectId) throw evalError('EVAL_STALE_REFERENCE', '元素引用已失效，请重新读取网页');
            const live = await send('Runtime.callFunctionOn', { objectId, functionDeclaration: 'function(){return this.isConnected && this.ownerDocument === document}', returnByValue: true }, context.sessionId);
            if (live.result?.value !== true) throw evalError('EVAL_STALE_REFERENCE', '元素引用已失效，请重新读取网页');
            callArgs.push({ objectId });
          }
          for (const file of resolvedFiles) {
            if (!target.check() || signal.aborted || !connection.contexts.some(c => c.uniqueId === context!.uniqueId)) {
              throw evalError('EVAL_STALE_CONTEXT', '页面已变化或任务已停止，脚本未执行');
            }
            const partsRes = await send('Runtime.callFunctionOn', {
              functionDeclaration: 'function(){return [];}',
              uniqueContextId: context.uniqueId,
              returnByValue: false,
              objectGroup: group,
            }, context.sessionId);
            if (partsRes.exceptionDetails || !partsRes.result?.objectId) {
              const reason = String(partsRes.exceptionDetails?.exception?.description ?? partsRes.exceptionDetails?.text ?? '').split('\n')[0];
              throw evalError('EVAL_CONTEXT_ERROR', `无法为文件 ${file.name} 初始化页面缓冲区${reason ? `: ${reason}` : ''}`);
            }
            const partsId = partsRes.result.objectId;
            for (let offset = 0; offset < file.bytes.length; offset += FILE_CHUNK_BYTES) {
              if (!target.check() || signal.aborted || !connection.contexts.some(c => c.uniqueId === context!.uniqueId)) {
                throw evalError('EVAL_STALE_CONTEXT', '页面已变化或任务已停止，脚本未执行');
              }
              const chunk = file.bytes.subarray(offset, offset + FILE_CHUNK_BYTES).toString('base64');
              const chunkRes = await send('Runtime.callFunctionOn', {
                objectId: partsId,
                functionDeclaration: 'function(b64){const raw=atob(b64);const buf=new Uint8Array(raw.length);for(let i=0;i<raw.length;i++)buf[i]=raw.charCodeAt(i);this.push(buf);return true;}',
                arguments: [{ value: chunk }],
                returnByValue: true,
              }, context.sessionId);
              if (chunkRes.exceptionDetails || chunkRes.result?.value !== true) {
                const reason = String(chunkRes.exceptionDetails?.exception?.description ?? chunkRes.exceptionDetails?.text ?? '').split('\n')[0];
                throw evalError('EVAL_CONTEXT_ERROR', `文件 ${file.name} 分片注入失败${reason ? `: ${reason}` : ''}`);
              }
            }
            const fileRes = await send('Runtime.callFunctionOn', {
              objectId: partsId,
              functionDeclaration: 'function(name,type){return new File(this,name,{type});}',
              arguments: [{ value: file.filename }, { value: file.mimeType }],
              returnByValue: false,
              objectGroup: group,
            }, context.sessionId);
            if (fileRes.exceptionDetails || !fileRes.result?.objectId) {
              const reason = String(fileRes.exceptionDetails?.exception?.description ?? fileRes.exceptionDetails?.text ?? '').split('\n')[0];
              throw evalError('EVAL_CONTEXT_ERROR', `无法在页面上下文中构造 File 对象: ${file.name}${reason ? `: ${reason}` : ''}`);
            }
            const fileObjectId = fileRes.result.objectId;
            const sizeCheck = await send('Runtime.callFunctionOn', {
              objectId: fileObjectId,
              functionDeclaration: 'function(expected){return this instanceof File && this.size === expected;}',
              arguments: [{ value: file.bytes.length }],
              returnByValue: true,
            }, context.sessionId);
            if (sizeCheck.exceptionDetails || sizeCheck.result?.value !== true) {
              throw evalError('EVAL_CONTEXT_ERROR', `文件 ${file.name} 注入完整性校验失败`);
            }
            callArgs.push({ objectId: fileObjectId });
          }
          if (!target.check() || signal.aborted) throw evalError('EVAL_STALE_CONTEXT', '页面已变化或任务已停止，脚本未执行');
          const refs = prepared.bindings.map((b, i) => `[${JSON.stringify(b.name)}]:__elements[${i}]`).join(',');
          const filesMap = resolvedFiles.map((f, i) => `[${JSON.stringify(f.name)}]:__files[${i}]`).join(',');
          const source = prepared.script.source;
          const userBody = prepared.script.format === 'function' ? `return await (\n${source}\n)({args,el,refs,files});` : prepared.script.format === 'expression' ? `return (\n${source}\n);` : source;
          const functionDeclaration = `async function(args,...__handles){const __elements=__handles.slice(0,${prepared.bindings.length});const __files=__handles.slice(${prepared.bindings.length});const el=${prepared.single ? '__elements[0]' : 'undefined'};const refs={${prepared.single ? '' : refs}};const files=Object.freeze({${filesMap}});return await(async()=>{\n${userBody}\n})();\n}\n//# sourceURL=dv-browser-eval-${executionId}.js\n`;
          const state: PendingExecution = { uniqueId:context.uniqueId, done: false };
          this.pending.set(page, state);
          executionStarted = true;
          const deadline=Date.now()+prepared.timeoutMs;
          const operation = sendDebuggerCommand(page, 'Runtime.callFunctionOn', { functionDeclaration, arguments: callArgs, uniqueContextId: context.uniqueId, awaitPromise: true, returnByValue: false, objectGroup: group, userGesture: false }, context.sessionId);
          operation.then(() => { state.done = true; }, () => { /* A detached transport does not prove execution stopped. */ });
          let response: any;
          try { response = await bounded(operation, signal, prepared.timeoutMs); }
          catch (error) {
            // Termination is best effort. Neither cancellation nor a successful termination rolls back writes.
            try { await bounded(sendDebuggerCommand(page, 'Runtime.terminateExecution', {}, context.sessionId), new AbortController().signal, 1000); } catch { /* Leave the target quarantined. */ }
            const code=signal.aborted?'EVAL_CANCELLED':(error as {code?:string}).code==='TOOL_TIMEOUT'?'EVAL_TIMEOUT':'EVAL_INTERRUPTED';
            throw evalError(code, '页面脚本执行中断，结果未知；请读取页面核实，不要重复执行', true, { cause: String(error), executionPending: !state.done, ...(logs.length?{logs}:{}) });
          }
          if (!target.check() || !connection.contexts.some(c => c.uniqueId === context!.uniqueId)) throw evalError('EVAL_CONTEXT_LOST', '脚本执行期间页面或 frame 已变化，结果未知', true);
          if (response.exceptionDetails) {
            const exception = response.exceptionDetails;
            const stack = String(exception.exception?.description ?? exception.text ?? '页面脚本执行失败').slice(0, 4000);
            throw evalError('EVAL_SCRIPT_ERROR', stack.split('\n')[0], true, { errorName: exception.exception?.className ?? 'Error', scriptStack: stack, logs });
          }
          const serializeSend:SendCommand=(method,params,sessionId)=>{
            if(Date.now()>=deadline)throw evalError('EVAL_RESULT_TIMEOUT','脚本已返回，但结果提取超时；请缩小返回值范围',true);
            return bounded(send(method,params,sessionId),signal,Math.max(1,deadline-Date.now()));
          };
          const serialized = await serializeRemote(response.result, serializeSend, context.sessionId);
          if (!target.check()) throw evalError('EVAL_CONTEXT_LOST', '脚本返回期间页面发生变化，结果未知', true);
          const result: Record<string, unknown> = {
            ...serialized,
            ...(response.result?.type === 'undefined' ? { value: null, undefinedResult: true, note: '脚本返回 undefined；语句块请显式 return 返回结果' } : {}),
            ...(response.result?.type === 'function' && prepared.script.format !== 'function'
              ? { functionResult: true, note: '脚本返回了未调用的函数对象；如需执行该函数，请使用 format="function" 或 IIFE' }
              : {}),
            executionId, tabId: target.tabId, frameId: prepared.identity?.frameId ?? 'f0', durationMs: Date.now() - startedAt, executionState: 'completed',
            ...(logs.length ? { logs, logsScope: '目标上下文在本次执行窗口内的日志，可能包含页面自身活动' } : {}),
          };
          if (Buffer.byteLength(JSON.stringify(result)) > 65536) { result.value = '[Truncated: result exceeds 64 KiB]'; result.truncated = true; }
          return result;
        } finally {
          connection.dispose();
          page.debugger.removeListener('message', consoleListener);
          try { await bounded(sendDebuggerCommand(page, 'Runtime.releaseObjectGroup', { objectGroup: group }, context?.sessionId), new AbortController().signal, 1000); } catch { /* Destroyed contexts already release handles. */ }
        }
      });
    } catch (error) {
      const e = error as Error & Record<string, any>;
      throw Object.assign(new Error(e.message), e, { code: typeof e.code==='string'?e.code:'EVAL_CONTEXT_ERROR', executionStarted, executionId, tabId: target.tabId, frameId: prepared.identity?.frameId ?? 'f0', durationMs: Date.now() - startedAt, executionState: executionStarted ? 'unknown' : 'not_started' });
    }
  }
}
