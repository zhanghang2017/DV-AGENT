import { randomUUID } from 'node:crypto';
import type { WebContents } from 'electron';
import type { SendCommand } from './browser-cdp-session.js';
import { bounded } from './control.js';
import { withDebugger } from './browser-cdp-session.js';

export interface EvalFrameIdentity { frameId: string; token: string; runner: any; url: string }
export const DOCUMENT_TOKEN = '__dvAgentEvalDocument';

/** Tokens live in Electron's isolated world and survive neither reload nor frame replacement. */
export async function snapshotEvalFrames(frames: Array<{ frameId: string; runner: any; url: string }>, signal: AbortSignal): Promise<Map<string, EvalFrameIdentity>> {
  const result = new Map<string, EvalFrameIdentity>();
  for (const frame of frames) {
    try {
      const token = await bounded(frame.runner.executeJavaScriptInIsolatedWorld(999, [{ code: `globalThis.${DOCUMENT_TOKEN} ??= ${JSON.stringify(randomUUID())}` }]), signal, 2000);
      if (typeof token === 'string') result.set(frame.frameId, { ...frame, token });
    } catch { signal.throwIfAborted(); /* A detached frame cannot supply usable references. */ }
  }
  return result;
}

export interface EvalContext { id: number; uniqueId: string; frameId: string; sessionId?: string; isDefault: boolean }

/** Convert an iframe-local viewport point through its actual owner frames, without URL matching. */
export async function framePointToPage(page:WebContents,identity:EvalFrameIdentity,point:{x:number;y:number},signal:AbortSignal){
  if(identity.frameId==='f0')return point;
  return withDebugger(page,signal,async send=>{
    const connection=await connectEvalContexts(page,send);
    try{
      const root=await connection.main();
      let current=(await connection.forDocument(identity)).main;
      let x=point.x,y=point.y;
      const visited=new Set<string>();
      while(current.uniqueId!==root.uniqueId){
        if(visited.has(current.uniqueId))throw new Error('无法映射 iframe 坐标');
        visited.add(current.uniqueId);
        let parent:EvalContext|undefined;
        for(const candidate of connection.contexts.filter(c=>c.isDefault&&!visited.has(c.uniqueId))){
          let objectId:string|undefined;
          try{
            const owner=await send('DOM.getFrameOwner',{frameId:current.frameId},candidate.sessionId);
            const resolved=await send('DOM.resolveNode',{backendNodeId:owner.backendNodeId,executionContextId:candidate.id},candidate.sessionId);
            objectId=resolved.object?.objectId;
            if(!objectId)continue;
            const offset=await send('Runtime.callFunctionOn',{objectId,functionDeclaration:'function(){if(this.ownerDocument!==document)return null;const r=this.getBoundingClientRect();return {x:r.left+this.clientLeft,y:r.top+this.clientTop}}',returnByValue:true},candidate.sessionId);
            if(!offset.result?.value)continue;
            x+=offset.result.value.x;y+=offset.result.value.y;parent=candidate;break;
          }catch{/* Try the next parent execution context. */}
          finally{if(objectId)await send('Runtime.releaseObject',{objectId},candidate.sessionId).catch(()=>{});}
        }
        if(!parent)throw new Error('目标 iframe 已变化，无法映射坐标，请重新读取网页');
        current=parent;
      }
      return {x:Math.round(x),y:Math.round(y)};
    }finally{connection.dispose();}
  });
}

/** WebFrameMain has no executeJavaScriptInIsolatedWorld API: use CDP-backed frame runners. */
export async function getCDPSnapshotFrames(page: WebContents, signal: AbortSignal) {
  return withDebugger(page, signal, async send => {
    const connection = await connectEvalContexts(page, send);
    try {
      const root = await connection.main();
      const frames: Array<{frameId: string; runner: any; url: string}> = [];
      const defaults = connection.contexts.filter(c => c.isDefault).sort((a,b) => Number(b.uniqueId===root.uniqueId)-Number(a.uniqueId===root.uniqueId));
      for (const context of defaults) {
        const world = await send('Page.createIsolatedWorld', {frameId:context.frameId,worldName:'dv-agent-eval'}, context.sessionId);
        const token = randomUUID();
        const initialized = await send('Runtime.evaluate', {expression:`({token:globalThis.${DOCUMENT_TOKEN}??=${JSON.stringify(token)},url:location.href})`,contextId:world.executionContextId,returnByValue:true},context.sessionId);
        if (!initialized.result?.value?.token) continue;
        const identity: EvalFrameIdentity = {frameId:context.uniqueId===root.uniqueId?'f0':`frame-${context.frameId}`,token:initialized.result.value.token,url:initialized.result.value.url,runner:undefined};
        const evaluate = (code: string, main: boolean) => withDebugger(page, signal, async nextSend => {
          const live = await connectEvalContexts(page, nextSend);
          try {
            const pair = await live.forDocument(identity);
            const chosen = main ? pair.main : pair.isolated;
            const result = await nextSend('Runtime.evaluate',{expression:code,uniqueContextId:chosen.uniqueId,returnByValue:true,awaitPromise:true},chosen.sessionId);
            if(result.exceptionDetails)throw new Error(result.exceptionDetails.exception?.description??result.exceptionDetails.text);
            return result.result?.value;
          } finally { live.dispose(); }
        });
        identity.runner={executeJavaScriptInIsolatedWorld:(_world:number,scripts:Array<{code:string}>)=>evaluate(scripts.map(s=>s.code).join('\n'),false),executeJavaScript:(code:string)=>evaluate(code,true)};
        frames.push({frameId:identity.frameId,runner:identity.runner,url:identity.url});
      }
      return frames;
    } finally { connection.dispose(); }
  });
}

/** Discovers main-world and isolated-world contexts, including out-of-process iframe targets. */
export async function connectEvalContexts(page: WebContents, send: SendCommand) {
  const contexts: EvalContext[] = [];
  const sessions = new Set<string>();
  const pending = new Set<Promise<unknown>>();
  const failures: unknown[] = [];
  let closed = false;
  const enable = async (sessionId?: string) => {
    await send('Runtime.enable', {}, sessionId);
    await send('Page.enable', {}, sessionId);
    await send('Target.setAutoAttach', { autoAttach: true, waitForDebuggerOnStart: false, flatten: true }, sessionId);
  };
  const onMessage = (_event: unknown, method: string, params: any, sessionId?: string) => {
    if (closed) return;
    if (method === 'Runtime.executionContextCreated') {
      const c = params.context;
      if (c?.auxData?.frameId) contexts.push({ id: c.id, uniqueId: c.uniqueId, frameId: c.auxData.frameId, sessionId, isDefault: c.auxData.isDefault === true });
    } else if (method === 'Runtime.executionContextDestroyed' || method === 'Runtime.executionContextsCleared') {
      for (let i = contexts.length - 1; i >= 0; i--) {
        if (contexts[i].sessionId === sessionId && (method.endsWith('Cleared') || contexts[i].id === params.executionContextId)) contexts.splice(i, 1);
      }
    } else if (method === 'Target.attachedToTarget' && params.targetInfo?.type === 'iframe' && !sessions.has(params.sessionId)) {
      sessions.add(params.sessionId);
      const task = enable(params.sessionId).catch(error => { failures.push(error); }).finally(() => pending.delete(task));
      pending.add(task);
    }
  };
  page.debugger.on('message', onMessage);
  const dispose = () => { closed = true; page.debugger.removeListener('message', onMessage); };
  try {
    await enable();
    while (pending.size) await Promise.all([...pending]);
    if(failures.length)throw failures[0];
    return {
      contexts,
      dispose,
      async main(): Promise<EvalContext> {
        const tree = await send('Page.getFrameTree');
        const frameId = tree?.frameTree?.frame?.id;
        const context = contexts.find(c => c.isDefault && c.frameId === frameId && !c.sessionId);
        if (!context) throw new Error('页面执行上下文不可用');
        return context;
      },
      async forDocument(identity: EvalFrameIdentity): Promise<{ main: EvalContext; isolated: EvalContext }> {
        for (const c of [...contexts]) {
          if (c.isDefault) continue;
          try {
            const result = await send('Runtime.evaluate', { expression: `globalThis.${DOCUMENT_TOKEN}`, contextId: c.id, returnByValue: true, timeout: 500 }, c.sessionId);
            if (result?.result?.value !== identity.token) continue;
            const main = contexts.find(m => m.isDefault && m.frameId === c.frameId && m.sessionId === c.sessionId);
            if (main) return { main, isolated: c };
          } catch { /* Context may have disappeared while discovering frames. */ }
        }
        throw Object.assign(new Error('页面或 iframe 文档已变化，请重新读取网页'), { code: 'EVAL_STALE_CONTEXT', executionStarted: false });
      },
    };
  } catch (error) {
    dispose();
    throw error;
  }
}
