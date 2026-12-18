import {createHash,randomUUID} from 'node:crypto';
import {mkdir,open,readFile,writeFile,rm,realpath} from 'node:fs/promises';
import path from 'node:path';
import {identifyImage} from './image-upload.js';

export const MAX_CHAT_IMAGE_BYTES=20*1024*1024;
export const MAX_CHAT_IMAGES=5;
export interface ImageMeta {id:string;name:string;mimeType:string;bytes:number;width:number;height:number;modelWidth:number;modelHeight:number}
type DecodedImage={png:Buffer;thumbnail?:Buffer;width:number;height:number;modelWidth:number;modelHeight:number};
export type ImageCodec=(bytes:Buffer)=>DecodedImage|Promise<DecodedImage>;
const validId=(id:unknown):id is string=>typeof id==='string'&&/^[a-f0-9-]{36}$/.test(id);
const checkSize=(size:number)=>{if(size<=0||size>MAX_CHAT_IMAGE_BYTES)throw new Error('图片不能为空且每张不能超过 20 MiB');};

/** Original files and normalized model images stay outside chat/checkpoint JSON. */
export class ChatImages {
  constructor(private directory:string,private codec:ImageCodec){}
  private folder(chatId:string){
    if(typeof chatId!=='string'||!chatId||chatId.length>100)throw Object.assign(new Error('无效对话 ID'),{code:'INVALID_ARGUMENT',executionStarted:false});
    const base=path.resolve(this.directory),folder=path.join(base,createHash('sha256').update(chatId).digest('hex'));
    if(path.dirname(folder)!==base)throw Object.assign(new Error('无效图片目录'),{code:'INVALID_ARGUMENT',executionStarted:false});
    return folder;
  }
  private file(chatId:string,id:string,extension:string){if(!validId(id))throw Object.assign(new Error('无效图片 ID'),{code:'INVALID_ARGUMENT',executionStarted:false});return path.join(this.folder(chatId),id+extension);}
  async stage(chatId:string,data:string,name:unknown='图片'){
    if(typeof data!=='string'||data.length>Math.ceil(MAX_CHAT_IMAGE_BYTES/3)*4||!data.length||/[^A-Za-z0-9+/=]/.test(data))throw new Error('图片数据无效或超过 20 MiB');
    const bytes=Buffer.from(data,'base64');
    if(bytes.toString('base64')!==data)throw new Error('图片数据无效');
    return this.save(chatId,bytes,name);
  }
  async save(chatId:string,bytes:Buffer,name:unknown='图片'){
    checkSize(bytes.length);
    const {mimeType}=identifyImage(bytes);
    if(!['image/png','image/jpeg','image/webp','image/gif'].includes(mimeType))throw new Error('仅支持 PNG、JPEG、WebP、GIF 图片');
    const decoded=await this.codec(bytes);
    if(!decoded.png.length||decoded.width<1||decoded.height<1)throw new Error('图片损坏或无法解码');
    const meta:ImageMeta={id:randomUUID(),name:typeof name==='string'?name.slice(0,200):'图片',mimeType,bytes:bytes.length,width:decoded.width,height:decoded.height,modelWidth:decoded.modelWidth,modelHeight:decoded.modelHeight};
    await mkdir(this.folder(chatId),{recursive:true});
    try{
      await writeFile(this.file(chatId,meta.id,'.original'),bytes,{flag:'wx'});
      await writeFile(this.file(chatId,meta.id,'.png'),decoded.png,{flag:'wx'});
      await writeFile(this.file(chatId,meta.id,'.thumb.png'),decoded.thumbnail??decoded.png,{flag:'wx'});
      await writeFile(this.file(chatId,meta.id,'.json'),JSON.stringify(meta),{flag:'wx'});
    }catch(error){await this.remove(chatId,meta.id);throw error;}
    return meta;
  }
  async meta(chatId:string,id:string):Promise<ImageMeta>{return JSON.parse(await readFile(this.file(chatId,id,'.json'),'utf8'));}
  async original(chatId:string,id:string){
    try{
      const meta=await this.meta(chatId,id);
      const bytes=await readFile(this.file(chatId,id,'.original'));
      checkSize(bytes.length);
      if(identifyImage(bytes).mimeType!==meta.mimeType)throw new Error('附件内容与元数据不符');
      return {bytes,filename:meta.name,mimeType:meta.mimeType};
    }catch(error){
      if((error as NodeJS.ErrnoException).code==='ENOENT')throw Object.assign(new Error('当前聊天中未找到图片附件'),{code:'ATTACHMENT_NOT_FOUND',path:'source.id'});
      throw error;
    }
  }
  async image(chatId:string,id:string){
    const meta=await this.meta(chatId,id),png=await readFile(this.file(chatId,id,'.png'));
    return {meta,content:[{type:'image',data:png.toString('base64'),mimeType:'image/png'}]};
  }
  async preview(chatId:string,id:string,fullSize=false){
    const meta=await this.meta(chatId,id);
    const bytes=await readFile(this.file(chatId,id,fullSize?'.png':'.thumb.png'));
    return {meta,url:'data:image/png;base64,'+bytes.toString('base64')};
  }
  async local(chatId:string,filePath:string,authorize:(scope:string,detail:string)=>Promise<void>,signal:AbortSignal){
    if(typeof filePath!=='string'||!path.isAbsolute(filePath)||filePath.includes('\0'))throw new Error('图片路径必须为本地绝对路径');
    const resolved=await realpath(filePath);
    await authorize('image-read:'+resolved,'读取本地图片并发送给当前模型：'+resolved);
    signal.throwIfAborted();
    const file=await open(resolved,'r');
    try{
      const stat=await file.stat();if(!stat.isFile())throw new Error('图片来源不是普通文件');checkSize(stat.size);
      const chunks:Buffer[]=[];let total=0;
      while(true){signal.throwIfAborted();const buffer=Buffer.alloc(256*1024);const {bytesRead}=await file.read(buffer,0,buffer.length,null);if(!bytesRead)break;total+=bytesRead;checkSize(total);chunks.push(buffer.subarray(0,bytesRead));}
      const meta=await this.save(chatId,Buffer.concat(chunks,total),path.basename(resolved));signal.throwIfAborted();
      return this.image(chatId,meta.id);
    }finally{await file.close();}
  }
  async remove(chatId:string,id:string){await Promise.all(['.json','.png','.thumb.png','.original'].map(ext=>rm(this.file(chatId,id,ext),{force:true})));}
  async removeChat(chatId:string){await rm(this.folder(chatId),{recursive:true,force:true});}
}
