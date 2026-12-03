import {createHash,randomUUID} from 'node:crypto';
import {open,realpath} from 'node:fs/promises';
import path from 'node:path';
import {bounded} from './control.js';

export const MAX_IMAGE_BYTES=128*1024*1024;
export type ImageSource={type:'file';path:string}|{type:'url';url:string}|{type:'attachment';id:string};
export interface OriginalImage {bytes:Buffer;filename:string;mimeType:string}
type Authorize=(scope:string,detail:string)=>Promise<void>;
interface PageBridge {executeJavaScript(code:string,userGesture?:boolean):Promise<any>}
const failure=(code:string,message:string,field='source')=>Object.assign(new Error(message),{code,path:field});

export function parseImageSource(value:any):ImageSource{
  if(!value||typeof value!=='object'||Array.isArray(value))throw failure('INVALID_ARGUMENT','请提供图片来源');
  if(value.type==='attachment'&&typeof value.id==='string'&&/^[a-f0-9-]{36}$/.test(value.id)&&Object.keys(value).every(k=>k==='type'||k==='id'))return {type:'attachment',id:value.id};
  if(value.type==='file'&&typeof value.path==='string'&&path.isAbsolute(value.path)&&!value.path.includes('\0')&&Object.keys(value).every(k=>k==='type'||k==='path'))return {type:'file',path:value.path};
  if(value.type==='url'&&typeof value.url==='string'&&Object.keys(value).every(k=>k==='type'||k==='url')){
    try{
      const url=new URL(value.url);
      if(['https:','http:'].includes(url.protocol)&&!url.username&&!url.password)return {type:'url',url:url.href};
    }catch{}
  }
  throw failure('INVALID_ARGUMENT','仅支持当前聊天附件 ID、本地绝对路径或 HTTP(S) 图片 URL');
}

export function identifyImage(bytes:Buffer):{mimeType:string;extension:string}{
  if(bytes.subarray(0,8).equals(Buffer.from([137,80,78,71,13,10,26,10])))return {mimeType:'image/png',extension:'png'};
  if(bytes[0]===255&&bytes[1]===216&&bytes[2]===255)return {mimeType:'image/jpeg',extension:'jpg'};
  if(/^GIF8[79]a/.test(bytes.toString('ascii',0,6)))return {mimeType:'image/gif',extension:'gif'};
  if(bytes.toString('ascii',0,4)==='RIFF'&&bytes.toString('ascii',8,12)==='WEBP')return {mimeType:'image/webp',extension:'webp'};
  const xml=bytes.toString('utf8',0,65536).replace(/^\uFEFF/,'').replace(/^(?:\s*(?:<\?xml[\s\S]*?\?>|<!--[\s\S]*?-->|<!DOCTYPE\s+svg[^>]*>))+\s*/i,'').trimStart();
  if(/^<svg(?:\s|\/?>)/i.test(xml))return {mimeType:'image/svg+xml',extension:'svg'};
  throw failure('INVALID_IMAGE','文件不是支持的 PNG、JPEG、GIF、WebP、SVG 图片');
}

function checkSize(size:number){
  if(size<=0||size>MAX_IMAGE_BYTES)throw failure('INVALID_IMAGE','图片不能为空且不能超过 128 MiB');
}

async function readLocal(filePath:string,signal:AbortSignal){
  const file=await open(filePath,'r');
  try{
    const stat=await file.stat();
    if(!stat.isFile())throw failure('INVALID_IMAGE','来源不是普通文件');
    checkSize(stat.size);
    const chunks:Buffer[]=[];let size=0;
    while(true){
      signal.throwIfAborted();
      const part=Buffer.alloc(256*1024);
      const {bytesRead}=await file.read(part,0,part.length,null);
      if(!bytesRead)break;
      size+=bytesRead;checkSize(size);chunks.push(part.subarray(0,bytesRead));
    }
    checkSize(size);
    return Buffer.concat(chunks,size);
  }finally{await file.close();}
}

export async function downloadImage(url:string,signal:AbortSignal,authorizeRedirect:(url:string)=>Promise<void>,fetcher=fetch){
  let current=url;
  for(let redirects=0;redirects<=5;redirects++){
    signal.throwIfAborted();
    const response=await fetcher(current,{signal,redirect:'manual'});
    if([301,302,303,307,308].includes(response.status)){
      await response.body?.cancel();
      const location=response.headers.get('location');
      if(!location||redirects===5)throw failure('DOWNLOAD_FAILED','图片重定向无效或过多');
      const next=parseImageSource({type:'url',url:new URL(location,current).href}) as Extract<ImageSource,{type:'url'}>;
      await authorizeRedirect(next.url);current=next.url;continue;
    }
    if(!response.ok||!response.body){await response.body?.cancel();throw failure('DOWNLOAD_FAILED',`图片下载 HTTP ${response.status}`);}
    const length=Number(response.headers.get('content-length'));
    if(length>MAX_IMAGE_BYTES){await response.body.cancel();throw failure('INVALID_IMAGE','图片超过 128 MiB');}
    const contentType=response.headers.get('content-type')?.split(';')[0].trim().toLowerCase();
    if(contentType&&contentType!=='application/octet-stream'&&!contentType.startsWith('image/')){
      await response.body.cancel();throw failure('INVALID_IMAGE','网络响应不是图片');
    }
    const reader=response.body.getReader(),chunks:Buffer[]=[];let size=0;
    try{
      while(true){
        signal.throwIfAborted();
        const {done,value}=await reader.read();if(done)break;
        size+=value.byteLength;checkSize(size);chunks.push(Buffer.from(value));
      }
      checkSize(size);
      const bytes=Buffer.concat(chunks,size),type=identifyImage(bytes);
      if(contentType&&contentType!=='application/octet-stream'&&contentType!==type.mimeType)throw failure('INVALID_IMAGE','响应 MIME 与图片内容不符');
      return bytes;
    }finally{await reader.cancel().catch(()=>{});reader.releaseLock();}
  }
  throw failure('DOWNLOAD_FAILED','图片重定向过多');
}

/** Transports a File to any page. No business SDK or upload endpoint is involved. */
export async function prepareImageInPage(options:{source:ImageSource;page:PageBridge;destination:string;authorize:Authorize;checkPage:()=>void;signal:AbortSignal;fetcher?:typeof fetch;resolveAttachment?:(id:string)=>Promise<OriginalImage>;track:(ref:string,cleanup:()=>Promise<void>)=>void;untrack:(ref:string)=>void}){
  const {page,destination,authorize,checkPage}=options;
  const signal=AbortSignal.any([options.signal,AbortSignal.timeout(180000)]);
  const ref='image_'+randomUUID().replace(/-/g,'');
  const refJSON=JSON.stringify(ref);
  let staged=false,complete=false;
  const checked=()=>{signal.throwIfAborted();checkPage();};
  const execute=(code:string)=>{checked();return bounded(page.executeJavaScript(code,true),signal,90000);};
  const cleanup=async()=>{
    try{await bounded(page.executeJavaScript(`(() => {const all=window.__DV_AGENT_IMAGES__;const t=all?.[${refJSON}];if(t){t.controller.abort();delete all[${refJSON}];}return true;})()`),new AbortController().signal,1000);}catch{/* Closed or unresponsive pages must not block task cleanup. */}
  };
  const grant=async(source:string)=>{
    const digest=createHash('sha256').update(JSON.stringify([destination,source])).digest('hex');
    await authorize('image-transfer:'+digest,`将图片传入网页 ${destination}\n来源：${source}\n目标网页可以读取图片。此工具不调用业务上传接口。`);
    checked();
  };
  try{
    checked();
    let source=options.source;
    if(source.type==='file')source={type:'file',path:await realpath(source.path)};
    await grant(source.type==='file'?source.path:source.type==='url'?source.url:'attachment:'+source.id);
    let bytes:Buffer,filename:string;
    if(source.type==='attachment'){
      if(!options.resolveAttachment)throw failure('ATTACHMENT_NOT_FOUND','当前聊天附件不可用','source.id');
      const original=await options.resolveAttachment(source.id);
      bytes=original.bytes;filename=original.filename;
      checkSize(bytes.length);
      if(identifyImage(bytes).mimeType!==original.mimeType)throw failure('INVALID_IMAGE','附件 MIME 与内容不符');
    }else{
      bytes=source.type==='file'?await readLocal(source.path,signal):await downloadImage(source.url,signal,grant,options.fetcher);
      filename=source.type==='file'?path.basename(source.path):'image';
    }
    checked();
    const {mimeType,extension}=identifyImage(bytes);
    const extensionPattern=extension==='jpg'?/\.jpe?g$/i:new RegExp('\\.'+extension+'$','i');
    filename=path.win32.basename(path.posix.basename(filename)).replace(/[\x00-\x1f]/g,'').slice(0,200)||'image';
    if(!extensionPattern.test(filename)){
      if(source.type==='file')throw failure('INVALID_IMAGE','本地图片扩展名与内容不符');
      filename=(filename.replace(/\.[^.]*$/,'')||'image')+'.'+extension;
    }
    staged=true;
    options.track(ref,cleanup);
    await execute(`(() => {const all=window.__DV_AGENT_IMAGES__??=Object.create(null);const controller=new AbortController();all[${refJSON}]={parts:[],controller,signal:controller.signal};return true;})()`);
    for(let offset=0;offset<bytes.length;offset+=256*1024){
      checked();
      const data=bytes.subarray(offset,offset+256*1024).toString('base64');
      await execute(`(() => {const t=window.__DV_AGENT_IMAGES__?.[${refJSON}];if(!t||t.signal.aborted)throw new Error('临时图片已失效');t.parts.push(Uint8Array.from(atob(${JSON.stringify(data)}),c=>c.charCodeAt(0)));return true;})()`);
    }
    checked();
    await execute(`(() => {const t=window.__DV_AGENT_IMAGES__?.[${refJSON}];if(!t||t.signal.aborted)throw new Error('临时图片已失效');t.file=new File(t.parts,${JSON.stringify(filename)},{type:${JSON.stringify(mimeType)}});delete t.parts;return true;})()`);
    checked();complete=true;
    return {ok:true,data:{ref,filename,mimeType,size:bytes.length}};
  }catch(error:any){
    if(options.signal.aborted||/用户拒绝/.test(error?.message||''))throw error;
    return {ok:false,error:{code:String(error.code&&typeof error.code==='string'&&/^[A-Z_]+$/.test(error.code)?error.code:'SOURCE_FAILED'),message:String(error.message||'无法传输图片'),path:String(error.path||'source')}};
  }finally{
    if(staged&&!complete){options.untrack(ref);await cleanup();}
  }
}
