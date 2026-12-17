import {createHash,randomUUID} from 'node:crypto';
import {open,rm} from 'node:fs/promises';
import path from 'node:path';
import {ArtifactsStore,chatArtifactHash,normalizeArtifactName} from './artifacts.js';
import type {Repository} from './repository.js';

const TEXT_LIMIT=1024*1024;
interface Revision {id:string;path:string;digest:string;position:number;createdAt:number}
interface Proposal {scope:string;version:string;before:string;after:string;start?:number;end?:number;restoreId?:string;expires:number}
const normalized=(value:string)=>value.replace(/\r\n?/g,'\n');
const digest=(value:Buffer)=>createHash('sha256').update(value).digest('hex');

function originalOffset(text:string,offset:number){
  let index=0;
  for(let i=0;i<offset;i++,index++)if(text[index]==='\r'&&text[index+1]==='\n')index++;
  return index;
}

export class ArtifactRevisions {
  private proposals=new Map<string,Proposal>();
  private transactions=new Map<string,Promise<unknown>>();
  constructor(private repository:Repository,private artifacts:ArtifactsStore){}

  clearProposals(){this.proposals.clear();}

  private async read(chatId:string,name:string,expected?:string){
    const file=await open(await this.artifacts.resolveExisting(chatId,name),'r');
    try{
      const bytes=Buffer.alloc(TEXT_LIMIT+1);
      let offset=0;
      while(offset<bytes.length){
        const {bytesRead}=await file.read(bytes,offset,bytes.length-offset,offset);
        if(!bytesRead)break;
        offset+=bytesRead;
      }
      if(offset>TEXT_LIMIT)throw new Error('文本编辑支持最多 1 MiB');
      const data=bytes.subarray(0,offset);
      if(expected&&digest(data)!==expected)throw new Error('修订文件已发生外部更改');
      return new TextDecoder('utf-8',{fatal:true,ignoreBOM:true}).decode(data);
    }finally{await file.close();}
  }

  async exportVersion(chatId:string,name:string,id:string,profileId:string){
    name=normalizeArtifactName(name);
    const chat=await this.repository.chat(chatId);
    if(!chat||(chat.profileId??'')!==profileId)throw new Error('产物不属于当前身份');
    const versions:Revision[]=await this.repository.call('artifactRevisions',{chatId,name});
    const version=versions.find(v=>v.id===id);
    if(!version)throw new Error('修订版本不存在');
    return Buffer.from(await this.read(chatId,version.path,version.digest));
  }

  private async publish(chatId:string,name:string,id:string,expectedVersion:string|null,content:string){
    if(Buffer.byteLength(content)>TEXT_LIMIT)throw new Error('修改后的文本 超过 1 MiB');
    const published=await this.artifacts.publishRevision(chatId,id,content,/\.txt$/i.test(name)?'.txt':'.md');
    const committed=await this.repository.call('artifactRevisionCommit',{chatId,name,id,expectedVersion,path:published.name,digest:published.digest});
    if(!committed){
      const orphan=await this.artifacts.resolveExisting(chatId,published.name).catch(()=>undefined);
      if(orphan)await rm(orphan,{force:true}).catch(()=>{});
    }
    return committed;
  }

  async request(action:string,args:any,profileId:string,suggest:(selection:string,instruction:string)=>Promise<string>){
    const name=normalizeArtifactName(args.name);
    const key=JSON.stringify([profileId,args.chatId,name]);
    if(action!=='open'&&action!=='commit')return this.operate(action,{...args,name},profileId,suggest);
    const previous=this.transactions.get(key)??Promise.resolve();
    const task=previous.catch(()=>{}).then(()=>this.operate(action,{...args,name},profileId,suggest));
    this.transactions.set(key,task);
    try{return await task;}finally{if(this.transactions.get(key)===task)this.transactions.delete(key);}
  }

  private async operate(action:string,args:any,profileId:string,suggest:(selection:string,instruction:string)=>Promise<string>){
    const {chatId}=args;
    const name:string=args.name;
    if(!['.md','.txt'].includes(path.extname(name).toLowerCase())||(name.startsWith('.')&&!/^\.deliveries\/[a-f0-9]{24}\/[^.]/.test(name))){
      throw new Error('只能编辑已交付的 Markdown 或 TXT 产物');
    }
    const chat=await this.repository.chat(chatId);
    if(!chat||(chat.profileId??'')!==profileId)throw new Error('产物不属于当前身份');
    const scope=JSON.stringify([profileId,chatId,name]);
    const list=():Promise<Revision[]>=>this.repository.call('artifactRevisions',{chatId,name});
    let revisions=await list();
    if(!revisions.length){
      if(action!=='open')throw new Error('请先打开产物工作区');
      await this.publish(chatId,name,randomUUID(),null,await this.read(chatId,name));
      revisions=await list();
    }
    const current=revisions[0];
    if(!current)throw new Error('无法读取当前修订');
    const currentText=await this.read(chatId,current.path,current.digest);
    const openCurrent=async()=>{
      const latest=await list(),head=latest[0];
      const escaped=head.path.split('/').map(encodeURIComponent).join('/');
      return {
        id:head.id,text:normalized(await this.read(chatId,head.path,head.digest)),
        previewUrl:`artifact://chat/${chatArtifactHash(chatId)}/${escaped}?preview=1`,
        versions:latest.map(({id,position,createdAt})=>({id,position,createdAt})),
      };
    };
    if(action==='open')return openCurrent();
    if(action==='discard'){
      if(this.proposals.get(args.proposalId)?.scope===scope)this.proposals.delete(args.proposalId);
      return true;
    }
    if(action==='commit'&&revisions.some(version=>version.id===args.proposalId))return openCurrent();
    if(args.version!==current.id)throw new Error('产物已更新，请查看最新版本后重试');
    if(action==='commit'){
      const proposal=this.proposals.get(args.proposalId);
      if(!proposal||proposal.scope!==scope||proposal.version!==current.id||proposal.expires<Date.now()){
        throw new Error('修改建议已失效');
      }
      let content:string;
      if(proposal.restoreId){
        const target=revisions.find(revision=>revision.id===proposal.restoreId);
        if(!target)throw new Error('找不到待恢复版本');
        content=await this.read(chatId,target.path,target.digest);
      }else{
        const start=proposal.start!,end=proposal.end!;
        const lineEnding=currentText.includes('\r\n')?'\r\n':'\n';
        content=currentText.slice(0,start)+normalized(proposal.after).replace(/\n/g,lineEnding)+currentText.slice(end);
      }
      if(!await this.publish(chatId,name,args.proposalId,current.id,content))throw new Error('产物已更新，请查看最新版本后重试');
      this.proposals.delete(args.proposalId);
      return openCurrent();
    }
    let fields:Pick<Proposal,'before'|'after'|'start'|'end'|'restoreId'>;
    if(action==='restore'){
      const target=revisions.find(revision=>revision.id===args.restoreId&&revision.id!==current.id);
      if(!target)throw new Error('请选择一个旧版本');
      fields={before:normalized(currentText),after:normalized(await this.read(chatId,target.path,target.digest)),restoreId:target.id};
    }else if(action==='suggest'){
      const {start,end,instruction}=args;
      if(!Number.isInteger(start)||!Number.isInteger(end)||start<0||end<=start||end>normalized(currentText).length
        ||end-start>12000||typeof instruction!=='string'||!instruction.trim()||instruction.length>2000){
        throw new Error('请选择 1–12000 个字符，并填写修改要求');
      }
      const begin=originalOffset(currentText,start),finish=originalOffset(currentText,end);
      const before=normalized(currentText.slice(begin,finish));
      const after=await suggest(before,instruction.trim());
      fields={before,after,start:begin,end:finish};
    }else throw new Error('未知产物修订操作');
    for(const [id,proposal] of this.proposals)if(proposal.expires<Date.now())this.proposals.delete(id);
    if(this.proposals.size>=24)this.proposals.delete(this.proposals.keys().next().value!);
    const id=randomUUID();
    this.proposals.set(id,{...fields,scope,version:current.id,expires:Date.now()+15*60_000});
    return {id,before:fields.before,after:fields.after};
  }
}
