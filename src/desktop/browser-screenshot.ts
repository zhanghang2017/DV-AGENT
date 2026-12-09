import {randomUUID} from 'node:crypto';
import {mkdir,writeFile,rm} from 'node:fs/promises';
import path from 'node:path';
import type {WebContents} from 'electron';
import {bounded} from './control.js';

const MAX_BYTES=10*1024*1024;
const MAX_MODEL_SIDE=1280;
function isPng(buf:Buffer){
  return buf.length>=24&&buf.subarray(0,8).toString('hex')==='89504e470d0a1a0a';
}
function checkSize(width:number,height:number){
  if(!Number.isFinite(width)||!Number.isFinite(height)||width<=0||height<=0||width>32767||height>32767||width*height>32_000_000)
    throw new Error('截图尺寸超限或无效，请改用较小的可见区域');
}

export async function captureScreenshot(options:{page:WebContents;directory:string;fullPage:boolean;selector?:string;url:string;signal:AbortSignal;checkPage:()=>void;beforeCapture?:()=>Promise<void>;afterCapture?:()=>Promise<void>}){
  const {page,directory,fullPage,selector,url,signal,checkPage,beforeCapture,afterCapture}=options;
  // One deadline covers capture and persistence. Late native results cannot save files.
  const controller=new AbortController();
  const abort=()=>controller.abort();
  signal.addEventListener('abort',abort,{once:true});
  if(signal.aborted)abort();
  const timer=setTimeout(abort,30000);
  const check=()=>{controller.signal.throwIfAborted();checkPage();};
  let attached=false,file:string|undefined,hookRan=false;
  try{
    check();
    if(beforeCapture){await beforeCapture();hookRan=true;check();}
    let png:Buffer,modelPng:Buffer|undefined;
    if(fullPage){
      if(page.isDevToolsOpened()||page.debugger.isAttached())throw new Error('整页截图需要空闲的调试连接，请关闭开发者工具后重试');
      const visibility=await bounded(page.executeJavaScriptInIsolatedWorld(999,[{code:'document.visibilityState'}]),controller.signal);
      check();
      if(visibility==='hidden')throw new Error('整页截图需要可见的网页，请先切换到目标标签页并恢复窗口后重试');
      page.debugger.attach('1.3');attached=true;
      const {cssContentSize}=await bounded(page.debugger.sendCommand('Page.getLayoutMetrics'),controller.signal);
      check();
      const width=Math.ceil(cssContentSize.width),height=Math.ceil(cssContentSize.height);
      checkSize(width,height);
      const result=await bounded(page.debugger.sendCommand('Page.captureScreenshot',{
        format:'png',fromSurface:true,captureBeyondViewport:true,
        clip:{x:cssContentSize.x,y:cssContentSize.y,width,height,scale:1}
      }),controller.signal);
      check();
      if(typeof result.data!=='string'||result.data.length>Math.ceil(MAX_BYTES/3)*4)throw new Error('PNG 截图超过 10 MiB，请改用可见区域');
      png=Buffer.from(result.data,'base64');
      if(Math.max(width,height)>MAX_MODEL_SIDE){
        const scale=MAX_MODEL_SIDE/Math.max(width,height);
        const scaled=await bounded(page.debugger.sendCommand('Page.captureScreenshot',{
          format:'png',fromSurface:true,captureBeyondViewport:true,
          clip:{x:cssContentSize.x,y:cssContentSize.y,width,height,scale}
        }),controller.signal);
        check();
        if(typeof scaled.data==='string'){
          const candidate=Buffer.from(scaled.data,'base64');
          if(isPng(candidate))modelPng=candidate;
        }
      }
    }else{
      let clipRect:{x:number;y:number;width:number;height:number}|undefined;
      if(selector){
        const rect=await bounded(page.executeJavaScriptInIsolatedWorld(999,[{code:`(() => {
          const el = document.querySelector(${JSON.stringify(selector)});
          if (!el) return null;
          el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
          const r = el.getBoundingClientRect();
          const x = Math.max(0, Math.floor(r.left));
          const y = Math.max(0, Math.floor(r.top));
          const right = Math.min(window.innerWidth, Math.ceil(r.right));
          const bottom = Math.min(window.innerHeight, Math.ceil(r.bottom));
          const width = right - x;
          const height = bottom - y;
          return width > 0 && height > 0 ? { x, y, width, height } : null;
        })()`}]),controller.signal);
        check();
        if(!rect||typeof rect.width!=='number'||typeof rect.height!=='number'||rect.width<=0||rect.height<=0)
          throw new Error('未找到可见的目标元素，请检查 selector 或改用默认可见区域截图');
        checkSize(rect.width,rect.height);
        clipRect=rect;
      }
      const image=await bounded(page.capturePage(clipRect,{stayHidden:true,stayAwake:true}),controller.signal);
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
    }
    check();
    if(png.length>MAX_BYTES)throw new Error('PNG 截图超过 10 MiB，请改用可见区域');
    if(!isPng(png))throw new Error('截图未返回有效 PNG');
    const width=png.readUInt32BE(16),height=png.readUInt32BE(20);checkSize(width,height);
    const sentPng=modelPng&&isPng(modelPng)?modelPng:png;
    const modelWidth=sentPng.readUInt32BE(16),modelHeight=sentPng.readUInt32BE(20);
    const scale=Number((modelWidth/width).toFixed(4));
    await mkdir(directory,{recursive:true});check();
    file=path.join(directory,`${new Date().toISOString().replace(/[:.]/g,'-')}-${randomUUID()}.png`);
    await writeFile(file,png,{flag:'wx',signal:controller.signal});check();
    return {path:file,url,width,height,modelWidth,modelHeight,scale,fullPage,...(selector?{selector}:{}),content:[{type:'image',mimeType:'image/png',data:sentPng.toString('base64')}]};
  }catch(error){
    if(file)await rm(file,{force:true});
    if(controller.signal.aborted)throw Object.assign(new Error(signal.aborted?'截图已停止':'截图超时，请重试'),{code:signal.aborted?'TOOL_CANCELLED':'TOOL_TIMEOUT'});
    throw error;
  }finally{
    if(hookRan&&afterCapture){try{await afterCapture();}catch{}}
    clearTimeout(timer);signal.removeEventListener('abort',abort);
    if(attached){try{if(page.debugger.isAttached())page.debugger.detach();}catch{/* Page may have closed. */}}
  }
}
