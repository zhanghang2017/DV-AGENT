import {randomUUID} from 'node:crypto';
import {mkdir,writeFile,rm} from 'node:fs/promises';
import path from 'node:path';
import type {WebContents} from 'electron';
import {bounded} from './control.js';

const MAX_BYTES=10*1024*1024;
const MAX_MODEL_SIDE=1280;
const TOTAL_BUDGET_MS=20_000;
const CAPTURE_STAGE_MS=8_000;
const PREPARE_STAGE_MS=4_000;
const CDP_CAPTURE_MS=12_000;
const SCALE_STAGE_MS=2_000;
const CLEANUP_TIMEOUT_MS=2_500;
function isPng(buf:Buffer){
  return buf.length>=24&&buf.subarray(0,8).toString('hex')==='89504e470d0a1a0a';
}
function checkSize(width:number,height:number){
  if(!Number.isFinite(width)||!Number.isFinite(height)||width<=0||height<=0||width>32767||height>32767||width*height>32_000_000)
    throw new Error('截图尺寸超限或无效，请改用较小的可见区域');
}
async function runCleanup(fn:()=>Promise<unknown>){
  let timer:NodeJS.Timeout|undefined;
  try{
    await Promise.race([fn(),new Promise<void>(resolve=>{timer=setTimeout(resolve,CLEANUP_TIMEOUT_MS);})]);
  }catch{}finally{if(timer)clearTimeout(timer);}
}

export async function captureScreenshot(options:{page:WebContents;directory:string;fullPage:boolean;selector?:string;url:string;signal:AbortSignal;checkPage:()=>void;beforeCapture?:()=>Promise<void>;afterCapture?:()=>Promise<void>}){
  const {page,directory,fullPage,selector,url,signal,checkPage,beforeCapture,afterCapture}=options;
  // Total 20s budget covers beforeCapture, capture/CDP fallback, and persistence. Late results cannot save files.
  const controller=new AbortController();
  const abort=()=>controller.abort();
  signal.addEventListener('abort',abort,{once:true});
  if(signal.aborted)abort();
  const timer=setTimeout(abort,TOTAL_BUDGET_MS);
  const check=()=>{
    controller.signal.throwIfAborted();
    try{checkPage();}catch(err){throw Object.assign(err instanceof Error?err:new Error(String(err)),{code:(err as any)?.code||'PAGE_CHANGED'});}
  };
  let attached=false,file:string|undefined,hookRan=false,stage='初始化';
  const deadline=Date.now()+TOTAL_BUDGET_MS;
  const remainingMs=()=>Math.max(1,deadline-Date.now());
  try{
    check();
    if(beforeCapture){stage='beforeCapture';hookRan=true;await bounded(beforeCapture(),controller.signal,Math.min(PREPARE_STAGE_MS,remainingMs()));check();}
    let png:Buffer,modelPng:Buffer|undefined;
    const captureViaCdp=async(clip:{x:number;y:number;width:number;height:number}|undefined)=>{
      if(page.isDevToolsOpened()||page.debugger.isAttached()){
        throw Object.assign(new Error('截图需要空闲的调试连接，请关闭开发者工具后重试'),{code:'DEVTOOLS_ATTACHED'});
      }
      page.debugger.attach('1.3');attached=true;
      let targetClip=clip;
      if(!targetClip){
        stage='Page.getLayoutMetrics';
        const {cssContentSize}=await bounded(page.debugger.sendCommand('Page.getLayoutMetrics'),controller.signal,Math.min(PREPARE_STAGE_MS,remainingMs()));
        check();
        targetClip={
          x:cssContentSize.x,
          y:cssContentSize.y,
          width:Math.ceil(cssContentSize.width),
          height:Math.ceil(cssContentSize.height)
        };
      }
      checkSize(targetClip.width,targetClip.height);
      stage='Page.captureScreenshot';
      const result=await bounded(page.debugger.sendCommand('Page.captureScreenshot',{
        format:'png',fromSurface:true,captureBeyondViewport:true,
        clip:{...targetClip,scale:1}
      }),controller.signal,Math.min(CDP_CAPTURE_MS,remainingMs()));
      check();
      if(typeof result.data!=='string'||result.data.length>Math.ceil(MAX_BYTES/3)*4)throw new Error('PNG 截图超过 10 MiB，请改用可见区域');
      const fullBuf=Buffer.from(result.data,'base64');
      let scaledBuf:Buffer|undefined;
      if(Math.max(targetClip.width,targetClip.height)>MAX_MODEL_SIDE&&remainingMs()>SCALE_STAGE_MS+1_000){
        stage='Page.captureScreenshot(scaled)';
        const scale=MAX_MODEL_SIDE/Math.max(targetClip.width,targetClip.height);
        const scaled=await bounded(page.debugger.sendCommand('Page.captureScreenshot',{
          format:'png',fromSurface:true,captureBeyondViewport:true,
          clip:{...targetClip,scale}
        }),controller.signal,SCALE_STAGE_MS).catch(()=>undefined);
        check();
        if(scaled&&typeof scaled.data==='string'){
          const candidate=Buffer.from(scaled.data,'base64');
          if(isPng(candidate))scaledBuf=candidate;
        }
      }
      return {fullBuf,scaledBuf};
    };
    if(fullPage){
      const captured=await captureViaCdp(undefined);
      png=captured.fullBuf;
      modelPng=captured.scaledBuf;
    }else{
      let clipRect:{x:number;y:number;width:number;height:number}|undefined;
      let pageClip:{x:number;y:number;width:number;height:number}|undefined;
      if(selector){
        stage='selector定位';
        const rawRect=await bounded(page.executeJavaScriptInIsolatedWorld(999,[{code:`(async () => {
          const el = document.querySelector(${JSON.stringify(selector)});
          if (!el) return null;
          el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          const r = el.getBoundingClientRect();
          if (r.width <= 0 || r.height <= 0) return null;
          const x = Math.max(0, Math.floor(r.left));
          const y = Math.max(0, Math.floor(r.top));
          const right = Math.min(window.innerWidth, Math.ceil(r.right));
          const bottom = Math.min(window.innerHeight, Math.ceil(r.bottom));
          const width = right - x;
          const height = bottom - y;
          const pageRect = {
            x: Math.max(0, Math.floor(r.left + window.scrollX)),
            y: Math.max(0, Math.floor(r.top + window.scrollY)),
            width: Math.ceil(r.width),
            height: Math.ceil(r.height)
          };
          return width > 0 && height > 0
            ? { viewport: { x, y, width, height }, page: pageRect }
            : { viewport: null, page: pageRect };
        })()`}]),controller.signal,CAPTURE_STAGE_MS);
        check();
        const rect=rawRect&&typeof rawRect==='object'&&!rawRect.page&&typeof rawRect.width==='number'&&typeof rawRect.height==='number'
          ?{viewport:rawRect,page:rawRect}
          :rawRect;
        if(!rect||!rect.page||typeof rect.page.width!=='number'||typeof rect.page.height!=='number'||rect.page.width<=0||rect.page.height<=0)
          throw new Error('未找到可见的目标元素，请检查 selector 或改用默认可见区域截图');
        pageClip=rect.page;
        if(rect.viewport&&rect.viewport.width>0&&rect.viewport.height>0){
          checkSize(rect.viewport.width,rect.viewport.height);
          clipRect=rect.viewport;
        }
      }
      try{
        if(selector&&!clipRect&&pageClip)throw new Error('ELEMENT_OUTSIDE_VIEWPORT');
        stage='capturePage';
        const image=await bounded(page.capturePage(clipRect,{stayHidden:true,stayAwake:true}),controller.signal,Math.min(CAPTURE_STAGE_MS,remainingMs()));
        check();
        const size=image.getSize();checkSize(size.width,size.height);
        png=image.toPNG();
        const rawW=isPng(png)?png.readUInt32BE(16):size.width;
        const rawH=isPng(png)?png.readUInt32BE(20):size.height;
        const maxSide=Math.max(rawW,rawH,size.width,size.height);
        if(maxSide>MAX_MODEL_SIDE&&typeof (image as any).resize==='function'){
          const ratio=MAX_MODEL_SIDE/maxSide;
          const resized=(image as any).resize({
            width:Math.max(1,Math.round(rawW*ratio)),
            height:Math.max(1,Math.round(rawH*ratio)),
            quality:'good'
          });
          const candidate=resized?.toPNG?.();
          if(Buffer.isBuffer(candidate)&&isPng(candidate))modelPng=candidate;
        }
      }catch(captureError){
        if(controller.signal.aborted)throw captureError;
        if(page.isDevToolsOpened()||page.debugger.isAttached()){
          throw Object.assign(new Error('截图失败且开发者工具或调试连接占用，无法回退 CDP 截图；请关闭开发者工具后重试'),{code:'DEVTOOLS_ATTACHED'});
        }
        let fallbackClip=pageClip;
        if(!fallbackClip){
          const vp=await bounded(page.executeJavaScriptInIsolatedWorld(999,[{code:`(() => ({
            x: Math.max(0, Math.floor(window.scrollX)),
            y: Math.max(0, Math.floor(window.scrollY)),
            width: Math.max(1, Math.ceil(window.innerWidth)),
            height: Math.max(1, Math.ceil(window.innerHeight))
          }))()`}]),controller.signal,CAPTURE_STAGE_MS).catch(()=>undefined);
          check();
          if(vp&&typeof vp.width==='number'&&typeof vp.height==='number'&&vp.width>0&&vp.height>0)fallbackClip=vp;
        }
        if(!fallbackClip)throw captureError;
        const captured=await captureViaCdp(fallbackClip);
        png=captured.fullBuf;
        modelPng=captured.scaledBuf;
      }
    }
    check();
    if(png.length>MAX_BYTES)throw new Error('PNG 截图超过 10 MiB，请改用可见区域');
    if(!isPng(png))throw new Error('截图未返回有效 PNG');
    const width=png.readUInt32BE(16),height=png.readUInt32BE(20);checkSize(width,height);
    const sentPng=modelPng&&isPng(modelPng)?modelPng:png;
    const modelWidth=sentPng.readUInt32BE(16),modelHeight=sentPng.readUInt32BE(20);
    const scale=Number((modelWidth/width).toFixed(4));
    stage='写入文件';
    await mkdir(directory,{recursive:true});check();
    file=path.join(directory,`${new Date().toISOString().replace(/[:.]/g,'-')}-${randomUUID()}.png`);
    await writeFile(file,png,{flag:'wx',signal:controller.signal});check();
    return {path:file,url,width,height,modelWidth,modelHeight,scale,fullPage,...(selector?{selector}:{}),content:[{type:'image',mimeType:'image/png',data:sentPng.toString('base64')}]};
  }catch(error){
    if(file)await runCleanup(()=>rm(file!,{force:true}));
    if(controller.signal.aborted||(error as {code?:string})?.code==='TOOL_TIMEOUT'){
      const timeoutMsg=`截图在「${stage}」阶段超时，${fullPage?'建议改用可见区域截图（fullPage: false）或指定较小 selector':'请缩小 selector 区域或稍后重试'}`;
      throw Object.assign(new Error(signal.aborted?'截图已停止':timeoutMsg),{code:signal.aborted?'TOOL_CANCELLED':'TOOL_TIMEOUT',stage});
    }
    throw error;
  }finally{
    clearTimeout(timer);signal.removeEventListener('abort',abort);
    if(hookRan&&afterCapture)await runCleanup(afterCapture);
    if(attached){try{if(page.debugger.isAttached())page.debugger.detach();}catch{/* Page may have closed. */}}
  }
}
