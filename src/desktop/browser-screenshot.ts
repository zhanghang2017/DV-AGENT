import {randomUUID} from 'node:crypto';
import {mkdir,writeFile,rm} from 'node:fs/promises';
import path from 'node:path';
import type {WebContents} from 'electron';
import {bounded} from './control.js';

const MAX_BYTES=10*1024*1024;
function checkSize(width:number,height:number){
  if(!Number.isFinite(width)||!Number.isFinite(height)||width<=0||height<=0||width>32767||height>32767||width*height>32_000_000)
    throw new Error('截图尺寸超限或无效，请改用较小的可见区域');
}

export async function captureScreenshot(options:{page:WebContents;directory:string;fullPage:boolean;url:string;signal:AbortSignal;checkPage:()=>void}){
  const {page,directory,fullPage,url,signal,checkPage}=options;
  // One deadline covers capture and persistence. Late native results cannot save files.
  const controller=new AbortController();
  const abort=()=>controller.abort();
  signal.addEventListener('abort',abort,{once:true});
  if(signal.aborted)abort();
  const timer=setTimeout(abort,30000);
  const check=()=>{controller.signal.throwIfAborted();checkPage();};
  let attached=false,file:string|undefined;
  try{
    check();
    let png:Buffer;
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
    }else{
      const image=await bounded(page.capturePage(undefined,{stayHidden:true,stayAwake:true}),controller.signal);
      check();
      const size=image.getSize();checkSize(size.width,size.height);
      png=image.toPNG();
    }
    check();
    if(png.length>MAX_BYTES)throw new Error('PNG 截图超过 10 MiB，请改用可见区域');
    if(png.length<24||png.subarray(0,8).toString('hex')!=='89504e470d0a1a0a')throw new Error('截图未返回有效 PNG');
    const width=png.readUInt32BE(16),height=png.readUInt32BE(20);checkSize(width,height);
    await mkdir(directory,{recursive:true});check();
    file=path.join(directory,`${new Date().toISOString().replace(/[:.]/g,'-')}-${randomUUID()}.png`);
    await writeFile(file,png,{flag:'wx',signal:controller.signal});check();
    return {path:file,url,width,height,fullPage,content:[{type:'image',mimeType:'image/png',data:png.toString('base64')}]};
  }catch(error){
    if(file)await rm(file,{force:true});
    if(controller.signal.aborted)throw Object.assign(new Error(signal.aborted?'截图已停止':'截图超时，请重试'),{code:signal.aborted?'TOOL_CANCELLED':'TOOL_TIMEOUT'});
    throw error;
  }finally{
    clearTimeout(timer);signal.removeEventListener('abort',abort);
    if(attached){try{if(page.debugger.isAttached())page.debugger.detach();}catch{/* Page may have closed. */}}
  }
}
