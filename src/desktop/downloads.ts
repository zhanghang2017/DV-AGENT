import {accessSync,constants,existsSync,mkdirSync} from 'node:fs';
import {link,open,rm,type FileHandle} from 'node:fs/promises';
import {createHash,randomUUID} from 'node:crypto';
import path from 'node:path';
import {Readable,Transform} from 'node:stream';
import type {ReadableStream as NodeReadableStream} from 'node:stream/web';
import {pipeline} from 'node:stream/promises';
import {InvalidPngError,PngValidator} from './png-validation.js';

const MAX_PNG_BYTES=128*1024*1024;
class ImageDownloadError extends Error {}

export type DownloadState='progressing'|'completed'|'cancelled'|'interrupted';

export interface DownloadEntry{
  id:string;
  filename:string;
  url:string;
  savePath:string;
  receivedBytes:number;
  totalBytes:number;
  state:DownloadState;
  created:number;
}

interface InternalEntry extends DownloadEntry{
  item?:Electron.DownloadItem;
  cancelTransfer?:()=>void;
}

/** Sanitizes a remote filename to a safe single-segment Windows/POSIX filename. */
export function sanitizeFilename(raw:string){
  const base=path.basename(String(raw??'').replace(/\\/g,'/')).replace(/[<>:"/\\|?*\x00-\x1f]/g,'_').replace(/^[\s.]+|[\s.]+$/g,'');
  return base||'download';
}

/** Returns a non-colliding file path in `directory` by appending `(n)` before the extension. */
export function uniqueDownloadPath(directory:string,filename:string,reserved:Set<string>=new Set()){
  const safe=sanitizeFilename(filename);
  const ext=path.extname(safe),stem=ext?safe.slice(0,-ext.length):safe;
  let index=0;
  while(true){
    const candidate=index===0?safe:`${stem} (${index})${ext}`;
    const full=path.join(directory,candidate);
    if(!reserved.has(full)&&!existsSync(full))return full;
    index++;
  }
}

/** Fetches and strictly validates a remote HTTPS PNG into an in-memory Buffer without touching user Downloads. */
export async function fetchValidatedPngBytes(value:string,filename:string,runSignal:AbortSignal,fetcher=fetch):Promise<Buffer>{
  runSignal.throwIfAborted();
  let url:URL;
  try{url=new URL(value);}catch{throw new Error('无效的图片下载地址');}
  if(url.protocol!=='https:'||url.username||url.password||url.port||typeof filename!=='string'||
    !/^[\w-]{1,125}\.png$/i.test(filename)||/^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])\./i.test(filename)){
    throw new Error('无效的图片下载信息');
  }
  const timeout=AbortSignal.timeout(90000);
  const signal=AbortSignal.any([runSignal,timeout]);
  let body:Response['body']=null;
  try{
    const response=await fetcher(url,{method:'GET',credentials:'omit',redirect:'error',signal});
    body=response.body;
    if(!response.ok||!body)throw new ImageDownloadError('图片下载失败，请重新导出');
    const length=Number(response.headers.get('content-length'));
    if(length>MAX_PNG_BYTES)throw new ImageDownloadError('PNG 超过下载大小限制');
    const png=new PngValidator();
    const chunks:Buffer[]=[];
    let received=0;
    const reader=body.getReader();
    try{
      while(true){
        const {done,value:chunk}=await reader.read();
        if(done)break;
        const buf=Buffer.from(chunk);
        received+=buf.byteLength;
        if(received>MAX_PNG_BYTES)throw new ImageDownloadError('PNG 超过下载大小限制');
        png.push(buf);
        chunks.push(buf);
      }
      png.finish();
    }finally{reader.releaseLock();}
    return Buffer.concat(chunks,received);
  }catch(error){
    if(runSignal.aborted)throw new Error('图片下载已取消');
    if(timeout.aborted)throw new Error('图片下载超时，请重试');
    if(error instanceof ImageDownloadError||error instanceof InvalidPngError)throw error;
    throw new Error('无法下载图片，请检查网络连接');
  }finally{
    if(body&&!body.locked)await body.cancel().catch(()=>{});
  }
}

/** Tracks browser downloads for a session and exposes safe control actions to the UI. */
export class DownloadManager{
  private entries:InternalEntry[]=[];
  private lastEmit=0;
  private emitTimer?:NodeJS.Timeout;

  constructor(
    private readonly directory:()=>string,
    private readonly emit:()=>void,
    private readonly openFile:(file:string)=>Promise<string>,
    private readonly revealFile:(file:string)=>void,
    private readonly onSaveError:(message:string)=>void=()=>{},
    private readonly shouldAskSave:()=>boolean=()=>false
  ){}

  attach(browserSession:Electron.Session){
    browserSession.on('will-download',(_event,item)=>{
      this.handleItem(item);
    });
  }

  handleItem(item:Electron.DownloadItem){
    let savePath:string;
    const askSave=this.shouldAskSave();
    try{
      const dir=this.directory();
      mkdirSync(dir,{recursive:true});
      accessSync(dir,constants.W_OK);
      const reserved=new Set(this.entries.filter(e=>e.state==='progressing').map(e=>e.savePath));
      savePath=uniqueDownloadPath(dir,item.getFilename(),reserved);
      if(askSave)item.setSaveDialogOptions({defaultPath:savePath});
      else item.setSavePath(savePath);
    }catch{
      item.cancel();
      this.onSaveError('无法保存下载，请检查系统下载目录');
      return;
    }
    const entry:InternalEntry={
      id:randomUUID(),
      filename:path.basename(savePath),
      url:item.getURL(),
      savePath,
      receivedBytes:item.getReceivedBytes(),
      totalBytes:item.getTotalBytes(),
      state:'progressing',
      created:Date.now(),
      item
    };
    this.addEntry(entry);
    item.on('updated',(_e,state)=>{
      const actual=item.getSavePath?.();
      if(actual){entry.savePath=actual;entry.filename=path.basename(actual);}
      entry.receivedBytes=item.getReceivedBytes();
      entry.totalBytes=item.getTotalBytes();
      if(state==='interrupted')entry.state='interrupted';
      this.scheduleEmit();
    });
    item.once('done',(_e,state)=>{
      const actual=item.getSavePath?.();
      if(actual){entry.savePath=actual;entry.filename=path.basename(actual);}
      entry.receivedBytes=item.getReceivedBytes();
      entry.totalBytes=item.getTotalBytes();
      entry.state=state==='completed'?'completed':state==='cancelled'?'cancelled':'interrupted';
      entry.item=undefined;
      this.emitDone();
    });
    return entry.id;
  }

  async savePng(value:string,filename:string,runSignal:AbortSignal,fetcher=fetch,beforePublish?:(target:string,digest:string)=>void){
    runSignal.throwIfAborted();
    let url:URL;
    try{url=new URL(value);}catch{throw new Error('无效的图片下载地址');}
    if(url.protocol!=='https:'||url.username||url.password||url.port||typeof filename!=='string'||
      !/^[\w-]{1,125}\.png$/i.test(filename)||/^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])\./i.test(filename)){
      throw new Error('无效的图片下载信息');
    }
    const dir=this.directory();
    mkdirSync(dir,{recursive:true});
    const nextPath=(current?:InternalEntry)=>uniqueDownloadPath(dir,filename,new Set(this.entries
      .filter(e=>e!==current&&e.state==='progressing').map(e=>e.savePath)));
    const controller=new AbortController();
    const timeout=AbortSignal.timeout(90000);
    const signal=AbortSignal.any([runSignal,controller.signal,timeout]);
    const savePath=nextPath();
    const entry:InternalEntry={id:randomUUID(),filename:path.basename(savePath),url:'',savePath,
      receivedBytes:0,totalBytes:0,state:'progressing',created:Date.now(),cancelTransfer:()=>controller.abort()};
    this.addEntry(entry);
    let file:FileHandle|undefined;
    let body:Response['body']=null;
    try{
      const response=await fetcher(url,{method:'GET',credentials:'omit',redirect:'error',signal});
      body=response.body;
      if(!response.ok||!body)throw new ImageDownloadError('图片下载失败，请重新导出');
      const length=Number(response.headers.get('content-length'));
      if(length>MAX_PNG_BYTES)throw new ImageDownloadError('PNG 超过下载大小限制');
      entry.totalBytes=Number.isFinite(length)&&length>0?length:0;
      const staged=path.join(dir,'.'+entry.id+'.part');
      file=await open(staged,'wx');
      const digest=createHash('sha256');
      const png=new PngValidator();
      const check=new Transform({
        transform:(chunk:Buffer,_encoding,callback)=>{
          entry.receivedBytes+=chunk.length;
          if(entry.receivedBytes>MAX_PNG_BYTES)return callback(new ImageDownloadError('PNG 超过下载大小限制'));
          digest.update(chunk);
          try{png.push(chunk);}catch(error){return callback(error as Error);}
          this.scheduleEmit();callback(null,chunk);
        },
        flush:callback=>{
          try{png.finish();}catch(error){return callback(error as Error);}
          callback();
        },
      });
      await pipeline(Readable.fromWeb(body as NodeReadableStream<Uint8Array>),check,file.createWriteStream(),{signal});
      const expectedDigest=digest.digest('hex');
      while(true){
        signal.throwIfAborted();
        beforePublish?.(entry.savePath,expectedDigest);
        try{
          await link(staged,entry.savePath);
          break;
        }catch(error){
          if((error as NodeJS.ErrnoException).code!=='EEXIST')throw error;
          entry.savePath=nextPath(entry);
          entry.filename=path.basename(entry.savePath);
        }
      }
      entry.state='completed';
      return {filename:entry.filename,path:entry.savePath};
    }catch(error){
      const cancelled=controller.signal.aborted||runSignal.aborted;
      entry.state=cancelled?'cancelled':'interrupted';
      if(cancelled)throw new Error('图片下载已取消');
      if(timeout.aborted)throw new Error('图片下载超时，请重试');
      if(error instanceof ImageDownloadError||error instanceof InvalidPngError)throw error;
      throw new Error('无法下载或保存图片，请检查网络和下载目录');
    }finally{
      if(body&&!body.locked)await body.cancel().catch(()=>{});
      if(file){
        await file.close().catch(()=>{});
        await rm(path.join(dir,'.'+entry.id+'.part'),{force:true}).catch(()=>{});
      }
      entry.cancelTransfer=undefined;
      this.emitDone();
    }
  }

  private addEntry(entry:InternalEntry){
    this.entries.unshift(entry);
    if(this.entries.length>50){
      for(let i=this.entries.length-1;i>=0;i--){
        if(this.entries[i].state!=='progressing'){this.entries.splice(i,1);break;}
      }
    }
    this.emit();
  }

  private emitDone(){
    if(this.emitTimer){clearTimeout(this.emitTimer);this.emitTimer=undefined;}
    this.lastEmit=Date.now();
    this.emit();
  }

  private scheduleEmit(){
    const now=Date.now();
    if(now-this.lastEmit>=120){
      if(this.emitTimer){clearTimeout(this.emitTimer);this.emitTimer=undefined;}
      this.lastEmit=now;this.emit();return;
    }
    if(!this.emitTimer)this.emitTimer=setTimeout(()=>{this.emitTimer=undefined;this.lastEmit=Date.now();this.emit();},120);
  }

  list():DownloadEntry[]{
    return this.entries.map(({item:_item,cancelTransfer:_cancelTransfer,...rest})=>({...rest}));
  }

  cancel(id:string){
    const entry=this.entries.find(e=>e.id===id);
    if(!entry)throw new Error('下载记录不存在');
    if(entry.state==='progressing'){
      entry.item?.cancel();
      entry.cancelTransfer?.();
    }
    return true;
  }

  async open(id:string){
    const entry=this.entries.find(e=>e.id===id);
    if(!entry||entry.state!=='completed')throw new Error('文件尚未下载完成');
    const error=await this.openFile(entry.savePath);
    if(error)throw new Error('无法打开已下载文件');
    return true;
  }

  reveal(id:string){
    const entry=this.entries.find(e=>e.id===id);
    if(!entry)throw new Error('下载记录不存在');
    this.revealFile(entry.savePath);
    return true;
  }

  clear(){
    this.entries=this.entries.filter(e=>e.state==='progressing');
    this.emit();
    return true;
  }
}
