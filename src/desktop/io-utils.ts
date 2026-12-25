import {createHash} from 'node:crypto';
import type {FileHandle} from 'node:fs/promises';

export const UUID_RE=/^[a-f0-9-]{36}$/;

export function isUuid(id:unknown):id is string{
  return typeof id==='string'&&UUID_RE.test(id);
}

export function chatStorageHash(chatId:string):string{
  if(typeof chatId!=='string'||!chatId||chatId.length>100)throw new Error('无效对话 ID');
  return createHash('sha256').update(chatId).digest('hex');
}

/** Reads up to `limit` bytes sequentially from an open file handle. */
export async function readHandleBytes(
  handle:FileHandle,
  limit:number,
  position:number|null=0,
):Promise<Buffer>{
  const buf=Buffer.allocUnsafe(limit);
  let offset=0;
  while(offset<limit){
    const {bytesRead}=await handle.read(buf,offset,limit-offset,position===null?null:position+offset);
    if(bytesRead<=0)break;
    offset+=bytesRead;
  }
  return offset===buf.length?buf:buf.subarray(0,offset);
}
