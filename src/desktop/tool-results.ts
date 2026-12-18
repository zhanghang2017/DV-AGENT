import {createHash,randomUUID} from 'node:crypto';
import {mkdir,readFile,writeFile,rm} from 'node:fs/promises';
import path from 'node:path';

export const MAX_TOOL_RESULT_BYTES=2*1024*1024;
const DEFAULT_READ_LIMIT=6000;
const MIN_READ_LIMIT=200;
const MAX_READ_LIMIT=16000;
const validId=(id:unknown):id is string=>typeof id==='string'&&/^[a-f0-9-]{36}$/.test(id);

interface StoredToolResult {
  ref:string;
  tool:string;
  totalChars:number;
  content:string;
}

/** Offloaded large tool results stay outside chat/checkpoint JSON and are scoped per conversation. */
export class ToolResults {
  constructor(private directory:string){}
  private folder(chatId:string){
    if(typeof chatId!=='string'||!chatId||chatId.length>100)throw new Error('无效对话 ID');
    const base=path.resolve(this.directory),folder=path.join(base,createHash('sha256').update(chatId).digest('hex'));
    if(path.dirname(folder)!==base)throw new Error('无效结果存储目录');
    return folder;
  }
  private file(chatId:string,ref:string){
    if(!validId(ref))throw new Error('无效结果句柄');
    return path.join(this.folder(chatId),ref+'.json');
  }
  async save(chatId:string,tool:unknown,content:unknown){
    if(typeof content!=='string'||!content.length)throw new Error('外存工具结果必须为非空文本');
    const bytes=Buffer.byteLength(content,'utf8');
    if(bytes>MAX_TOOL_RESULT_BYTES)throw new Error('工具结果超过 2 MiB 外存上限');
    const ref=randomUUID();
    const toolName=typeof tool==='string'&&tool.trim()?tool.trim().slice(0,200):'tool';
    const record:StoredToolResult={ref,tool:toolName,totalChars:content.length,content};
    await mkdir(this.folder(chatId),{recursive:true});
    await writeFile(this.file(chatId,ref),JSON.stringify(record),{flag:'wx'});
    return {ref,tool:toolName,totalChars:content.length,bytes};
  }
  async read(chatId:string,ref:unknown,options:{offset?:unknown;limit?:unknown;query?:unknown}={}){
    if(!validId(ref))throw new Error('无效结果句柄');
    let record:StoredToolResult;
    try{
      record=JSON.parse(await readFile(this.file(chatId,ref),'utf8'));
    }catch(error:any){
      if(error?.code==='ENOENT')throw new Error('外存工具结果不存在或已过期');
      throw error;
    }
    const rawLimit=options.limit===undefined?DEFAULT_READ_LIMIT:Number(options.limit);
    if(!Number.isFinite(rawLimit))throw new Error('无效读取长度');
    const limit=Math.max(MIN_READ_LIMIT,Math.min(MAX_READ_LIMIT,Math.trunc(rawLimit)));
    const text=record.content;

    if(options.query!==undefined&&options.query!==null&&String(options.query).trim()!==''){
      if(typeof options.query!=='string')throw new Error('检索词必须为字符串');
      const query=options.query.trim().slice(0,200);
      const lower=text.toLowerCase(),needle=query.toLowerCase();
      const ranges:[number,number][]=[];
      let pos=0,matchCount=0;
      while(pos<lower.length){
        const idx=lower.indexOf(needle,pos);
        if(idx<0)break;
        matchCount++;
        if(ranges.length<20){
          const start=Math.max(0,idx-200),end=Math.min(text.length,idx+needle.length+200);
          const prev=ranges.at(-1);
          if(prev&&start<=prev[1])prev[1]=Math.max(prev[1],end);
          else ranges.push([start,end]);
        }
        pos=idx+Math.max(1,needle.length);
      }
      let out='';
      for(const [start,end] of ranges){
        const piece=`[${start}..${end}] ${text.slice(start,end)}`;
        if(out.length+piece.length+2>limit)break;
        out+=(out?'\n...\n':'')+piece;
      }
      return {ref,tool:record.tool,totalChars:record.totalChars,query,matchCount,content:out};
    }

    const rawOffset=options.offset===undefined?0:Number(options.offset);
    if(!Number.isFinite(rawOffset)||rawOffset<0)throw new Error('无效起始偏移量');
    const offset=Math.min(text.length,Math.trunc(rawOffset));
    const slice=text.slice(offset,offset+limit);
    const nextOffset=offset+slice.length<text.length?offset+slice.length:null;
    return {ref,tool:record.tool,totalChars:record.totalChars,offset,limit,hasMore:nextOffset!==null,nextOffset,content:slice};
  }
  async removeChat(chatId:string){
    await rm(this.folder(chatId),{recursive:true,force:true});
  }
}
