import {createHash,randomUUID} from 'node:crypto';
import {link,lstat,mkdir,open,readdir,readFile,realpath,rename,rm,stat} from 'node:fs/promises';
import path from 'node:path';
import {chatStorageHash,readHandleBytes} from './io-utils.js';

export const MAX_ARTIFACT_BYTES=10*1024*1024;
const DEFAULT_READ_LIMIT=8000;
const MAX_READ_LIMIT=24000;

function closestLineHint(original:string,target:string):string{
  const firstLine=target.split(/\r?\n/).find(l=>l.trim().length>0)?.trim()??'';
  if(firstLine.length<4)return '';
  const needle=firstLine.slice(0,120);
  const grams=new Set<string>();
  for(let i=0;i<=needle.length-4;i++)grams.add(needle.slice(i,i+4));
  if(!grams.size)return '';
  const lines=original.split(/\r?\n/);
  let bestLine=-1,bestScore=0,bestText='';
  for(let i=0;i<lines.length&&i<5000;i++){
    const line=lines[i];
    if(line.trim().length<4)continue;
    let hits=0;
    for(const g of grams)if(line.includes(g))hits++;
    const score=hits/grams.size;
    if(score>bestScore){bestScore=score;bestLine=i+1;bestText=line.trim();}
  }
  if(bestLine===-1||bestScore<0.25)return '';
  return `（最接近第 ${bestLine} 行：${bestText.slice(0,160)}）`;
}

const MIME_TYPES:Record<string,string>={
  '.html':'text/html; charset=utf-8',
  '.htm':'text/html; charset=utf-8',
  '.css':'text/css; charset=utf-8',
  '.js':'text/javascript; charset=utf-8',
  '.mjs':'text/javascript; charset=utf-8',
  '.json':'application/json; charset=utf-8',
  '.md':'text/markdown; charset=utf-8',
  '.txt':'text/plain; charset=utf-8',
  '.csv':'text/csv; charset=utf-8',
  '.svg':'image/svg+xml',
  '.png':'image/png',
  '.jpg':'image/jpeg',
  '.jpeg':'image/jpeg',
  '.webp':'image/webp',
  '.pdf':'application/pdf',
  '.docx':'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
  '.xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
  '.pptx':'application/vnd.openxmlformats-officedocument.presentationml.presentation',
};

export function artifactMimeType(filename:string){
  return MIME_TYPES[path.extname(filename).toLowerCase()]??'application/octet-stream';
}

export const chatArtifactHash=chatStorageHash;

export function normalizeArtifactName(raw:unknown):string{
  if(typeof raw!=='string')throw new Error('产物文件名必须为字符串');
  const trimmed=raw.trim().replace(/\\/g,'/');
  if(!trimmed||trimmed.length>200||trimmed.startsWith('/')||/^[A-Za-z]:/.test(trimmed)||trimmed.includes('\0'))throw new Error('无效产物文件名');
  const parts=trimmed.split('/').filter(Boolean);
  if(!parts.length||parts.some(p=>p==='.'||p==='..'||(process.platform==='win32'&&/[. ]$/.test(p))||/[<>:"|?*\x00-\x1f]/.test(p)))throw new Error('产物文件名包含非法字符');
  return parts.join('/');
}

const RUN_DRAFTS = '.run-files';
const RUN_DELIVERIES = '.deliveries';
const isRunDirectory = (name:string) => [RUN_DRAFTS,RUN_DELIVERIES].includes(name.toLowerCase());
const runKey = (runId:string) => createHash('sha256').update(runId).digest('hex').slice(0,24);

export interface ArtifactMeta{
  id:string;
  name:string;
  displayName?:string;
  path:string;
  previewUrl:string;
  mimeType:string;
  version?:string;
  digest?:string;
  storageScope?:'draft'|'session';
  verified?:boolean;
  sizeBytes:number;
  updatedAt:number;
}

function artifactVersion(storageScope:'draft'|'session',digest:string,runId?:string):string{
  return storageScope==='draft'&&runId?`draft:${runKey(runId)}:${digest}`:`session:${digest}`;
}

export interface ArtifactWriteOptions{
  append?:boolean;
  createOnly?:boolean;
}

export interface ArtifactEditOptions{
  expectedVersion?:string;
  expectedDigest?:string;
  expectedStorageScope?:'draft'|'session';
}

/** Per-conversation controlled artifact workspace with safe artifact:// URL mapping. */
const IGNORED_DIRS=new Set(['__pycache__','node_modules']);
const HELPER_SCRIPT_EXTS=new Set(['.py','.sh','.ps1','.bat','.cmd']);

function isIgnoredSegment(name:string){
  return name.startsWith('.')||IGNORED_DIRS.has(name);
}

function isHelperScript(name:string){
  const ext=path.extname(name).toLowerCase();
  return HELPER_SCRIPT_EXTS.has(ext);
}

export class ArtifactsStore{
  private targetLocks=new Map<string,Promise<void>>();

  constructor(private directory:string){}

  private async normalizeLockKey(target:string):Promise<string>{
    const resolvedBase=this.baseDir();
    let realBase=resolvedBase;
    try{
      realBase=await realpath(resolvedBase);
    }catch{
      // Base directory may not exist yet before the first write.
    }
    const rel=path.relative(resolvedBase,path.resolve(target));
    const canonical=path.resolve(realBase,rel);
    return process.platform==='win32'?canonical.toLowerCase():canonical;
  }

  private async withTargetLock<T>(target:string,fn:()=>Promise<T>):Promise<T>{
    const key=await this.normalizeLockKey(target);
    const prev=this.targetLocks.get(key)??Promise.resolve();
    let release!:()=>void;
    const gate=new Promise<void>(resolve=>{release=resolve;});
    const tail=prev.then(()=>gate,()=>gate);
    this.targetLocks.set(key,tail);
    await prev.catch(()=>{});
    try{
      return await fn();
    }finally{
      release();
      if(this.targetLocks.get(key)===tail){
        this.targetLocks.delete(key);
      }
    }
  }

  private baseDir(){return path.resolve(this.directory);}

  folder(chatId:string){
    const base=this.baseDir(),dir=path.join(base,chatArtifactHash(chatId));
    if(path.dirname(dir)!==base)throw new Error('无效产物存储目录');
    return dir;
  }

  resolvePath(chatId:string,filename:unknown){
    const name=normalizeArtifactName(filename);
    const dir=this.folder(chatId);
    const target=path.resolve(dir,name);
    if(!target.startsWith(dir+path.sep))throw new Error('产物路径越界');
    return {name,dir,target};
  }

  previewUrl(chatId:string,name:string){
    const hash=chatArtifactHash(chatId);
    const encoded=name.split('/').map(seg=>encodeURIComponent(seg)).join('/');
    return `artifact://chat/${hash}/${encoded}`;
  }

  private meta(chatId:string,name:string,filePath:string,sizeBytes:number,updatedAt:number):ArtifactMeta{
    const id=createHash('sha256').update(`${chatId}:${name}`).digest('hex').slice(0,16);
    return {id,name,path:filePath,previewUrl:this.previewUrl(chatId,name),mimeType:artifactMimeType(name),sizeBytes,updatedAt};
  }

  private isWithinRealDir(realBase:string,realTarget:string){
    return realTarget===realBase||realTarget.startsWith(realBase+path.sep);
  }

  private async assertExistingWithin(baseDir:string,targetPath:string):Promise<string>{
    let realBase:string;
    try{
      const baseStat=await lstat(baseDir);
      if(baseStat.isSymbolicLink())throw new Error('产物目录不允许包含符号链接');
      realBase=await realpath(baseDir);
    }catch(error:any){
      if(error?.code==='ENOENT')throw new Error('产物文件不存在');
      throw error;
    }
    const resolvedBase=path.resolve(baseDir);
    let current=path.resolve(targetPath);
    while(true){
      let st;
      try{
        st=await lstat(current);
      }catch(error:any){
        if(error?.code==='ENOENT')throw new Error('产物文件不存在');
        throw error;
      }
      if(st.isSymbolicLink())throw new Error('产物路径不允许包含符号链接');
      if(current===resolvedBase)break;
      const parent=path.dirname(current);
      if(parent===current)break;
      current=parent;
    }
    const realTarget=await realpath(targetPath);
    if(!this.isWithinRealDir(realBase,realTarget))throw new Error('产物路径越界');
    return realTarget;
  }

  private async writeUnlocked(
    chatId:string,
    relative:string,
    name:string,
    dir:string,
    target:string,
    chunk:Buffer,
    storageScope:'draft'|'session',
    runId:string|undefined,
    append:boolean,
    createOnly:boolean,
  ):Promise<ArtifactMeta>{
    await mkdir(dir,{recursive:true});
    const dirStat=await lstat(dir);
    if(dirStat.isSymbolicLink())throw new Error('产物目录不允许包含符号链接');
    const realDir=await realpath(dir);
    const relParts=path.relative(dir,target).split(path.sep).filter(Boolean);
    let probe=dir;
    for(const part of relParts){
      probe=path.join(probe,part);
      try{
        const st=await lstat(probe);
        if(st.isSymbolicLink())throw new Error('产物路径不允许包含符号链接');
        const realProbe=await realpath(probe);
        if(!this.isWithinRealDir(realDir,realProbe))throw new Error('产物路径越界');
      }catch(error:any){
        if(error?.code==='ENOENT')break;
        throw error;
      }
    }
    let buf=chunk;
    if(append){
      try{
        const existingTarget=await this.assertExistingWithin(dir,target);
        const existingBuf=await readFile(existingTarget);
        if(existingBuf.byteLength+chunk.byteLength>MAX_ARTIFACT_BYTES){
          throw new Error('产物文件超过 10 MiB 大小上限');
        }
        buf=Buffer.concat([existingBuf,chunk]);
      }catch(error:any){
        if(error?.code!=='ENOENT'&&error?.message!=='产物文件不存在')throw error;
      }
    }
    await mkdir(path.dirname(target),{recursive:true});
    const expectedDigest=createHash('sha256').update(buf).digest('hex');
    if(createOnly){
      // Exclusive creation via O_CREAT | O_EXCL guarantees existing files are never overwritten.
      let file;
      try{
        file=await open(target,'wx');
      }catch(error:any){
        if(error?.code==='EEXIST'){
          const existsErr:any=new Error(`文件已存在，排他创建已拒绝覆盖：${relative}`);
          existsErr.code='ALREADY_EXISTS';
          throw existsErr;
        }
        throw error;
      }
      try{
        await file.writeFile(buf);
      }finally{
        await file.close();
      }
    }else{
      // Publish a complete revision so concurrent readers cannot see a partial overwrite.
      const temporary=path.join(path.dirname(target),`.write-${randomUUID()}`);
      const file=await open(temporary,'wx');
      try{
        try{await file.writeFile(buf);}finally{await file.close();}
        await rename(temporary,target);
      }finally{
        await rm(temporary,{force:true});
      }
    }
    const realTarget=await this.assertExistingWithin(dir,target);
    const actualBuf=await readFile(realTarget);
    const actualDigest=createHash('sha256').update(actualBuf).digest('hex');
    if(actualDigest!==expectedDigest){
      const verifyErr:any=new Error(`写后内容核验失败：${relative}`);
      verifyErr.code='WRITE_VERIFICATION_FAILED';
      throw verifyErr;
    }
    const st=await stat(realTarget);
    const meta=this.meta(chatId,name,target,st.size,Math.round(st.mtimeMs));
    meta.storageScope=storageScope;
    meta.digest=actualDigest;
    meta.version=artifactVersion(storageScope,actualDigest,runId);
    meta.verified=true;
    return runId?{...meta,name:relative}:meta;
  }

  async write(
    chatId:string,
    filename:unknown,
    content:unknown,
    encoding:'utf8'|'base64'='utf8',
    runId?:string,
    appendOrOptions:boolean|ArtifactWriteOptions=false,
  ):Promise<ArtifactMeta>{
    const opts:ArtifactWriteOptions=typeof appendOrOptions==='boolean'?{append:appendOrOptions}:(appendOrOptions??{});
    const append=opts.append===true;
    const createOnly=opts.createOnly===true;
    if(createOnly&&append)throw new Error('排他新建模式禁止追加写入');
    if(createOnly&&encoding!=='utf8')throw new Error('排他新建模式仅支持 UTF-8 文本');
    if(typeof content!=='string')throw new Error('产物内容必须为字符串');
    const chunk=encoding==='base64'?Buffer.from(content,'base64'):Buffer.from(content,'utf8');
    if(chunk.byteLength>MAX_ARTIFACT_BYTES)throw new Error('产物文件超过 10 MiB 大小上限');
    const relative=normalizeArtifactName(filename);
    if(isRunDirectory(relative.split('/')[0]))throw new Error('内部产物目录不可写');
    const storageScope:'draft'|'session'=runId?'draft':'session';
    const {name,dir,target}=this.resolvePath(chatId,runId?this.draftName(runId,relative):relative);
    return this.withTargetLock(target,()=>this.writeUnlocked(chatId,relative,name,dir,target,chunk,storageScope,runId,append,createOnly));
  }

  async edit(
    chatId:string,
    filename:unknown,
    edits:unknown,
    runId?:string,
    options:ArtifactEditOptions={},
  ):Promise<ArtifactMeta&{replacements:number;previews:string[]}>{
    if(!Array.isArray(edits)||edits.length===0||edits.length>50){
      throw new Error('edits 必须为包含 1 到 50 项的非空数组');
    }
    const relative=normalizeArtifactName(filename);
    if(isRunDirectory(relative.split('/')[0]))throw new Error('内部产物目录不可写');
    const storageScope:'draft'|'session'=runId?'draft':'session';
    const expectedScope=options.expectedStorageScope;
    if(expectedScope&&expectedScope!==storageScope){
      const scopeErr:any=new Error(`目标存储作用域不匹配：预期 ${expectedScope}，实际 ${storageScope}`);
      scopeErr.code='TARGET_SCOPE_MISMATCH';
      throw scopeErr;
    }
    if(typeof options.expectedVersion==='string'&&options.expectedVersion.trim()){
      const ev=options.expectedVersion.trim();
      const expectedPrefix=storageScope==='draft'&&runId?`draft:${runKey(runId)}:`:'session:';
      if(!ev.startsWith(expectedPrefix)){
        const scopeErr:any=new Error(`版本作用域不匹配（禁止跨草稿与会话原件编辑）：${relative}`);
        scopeErr.code='TARGET_SCOPE_MISMATCH';
        throw scopeErr;
      }
    }
    const targetName=runId?this.draftName(runId,relative):relative;
    const {name,dir,target}=this.resolvePath(chatId,targetName);
    return this.withTargetLock(target,async()=>{
      const realTarget=await this.resolveExisting(chatId,targetName);
      const st=await stat(realTarget);
      if(st.size>MAX_ARTIFACT_BYTES)throw new Error('产物文件超过 10 MiB 大小上限');
      const originalBuf=await readFile(realTarget);
      const originalDigest=createHash('sha256').update(originalBuf).digest('hex');
      const originalVersion=artifactVersion(storageScope,originalDigest,runId);
      if(typeof options.expectedVersion==='string'&&options.expectedVersion.trim()&&options.expectedVersion.trim()!==originalVersion){
        const conflictErr:any=new Error(`文件版本已变化，拒绝过期编辑：${relative}`);
        conflictErr.code='VERSION_CONFLICT';
        throw conflictErr;
      }
      if(typeof options.expectedDigest==='string'&&options.expectedDigest.trim()&&options.expectedDigest.trim()!==originalDigest){
        const conflictErr:any=new Error(`文件内容摘要已变化，拒绝过期编辑：${relative}`);
        conflictErr.code='VERSION_CONFLICT';
        throw conflictErr;
      }
      const original=originalBuf.toString('utf8');
      const located:Array<{start:number;end:number;replacement:string}>=[];
      for(let idx=0;idx<edits.length;idx++){
        const item=edits[idx];
        const prefix=`第 ${idx+1} 项 edit `;
        if(!item||typeof item!=='object'||Array.isArray(item)){
          throw new Error(`${prefix}必须为包含 target 和 replacement 的对象`);
        }
        const {target:editTarget,replacement}=item as {target?:unknown;replacement?:unknown};
        if(typeof editTarget!=='string'||editTarget.length===0||typeof replacement!=='string'){
          throw new Error(`${prefix}需要非空字符串 target 和字符串 replacement`);
        }
        if(editTarget===replacement){
          throw new Error(`${prefix}replacement 与 target 完全相同，无需重复替换`);
        }
        const first=original.indexOf(editTarget);
        if(first===-1){
          const hint=closestLineHint(original,editTarget);
          throw new Error(`${prefix}未在产物中找到目标文本片段：${editTarget.slice(0,80)}${hint}`);
        }
        if(original.indexOf(editTarget,first+1)!==-1){
          throw new Error(`${prefix}目标文本片段匹配多处，请补充更多上下文使其唯一：${editTarget.slice(0,80)}`);
        }
        located.push({start:first,end:first+editTarget.length,replacement});
      }
      located.sort((a,b)=>a.start-b.start);
      for(let i=1;i<located.length;i++){
        if(located[i].start<located[i-1].end)throw new Error('多个 edit 的目标区间存在重叠');
      }
      let updated='',cursor=0;
      const updatedRanges:Array<{start:number;end:number}>=[];
      for(const span of located){
        updated+=original.slice(cursor,span.start);
        const newStart=updated.length;
        updated+=span.replacement;
        updatedRanges.push({start:newStart,end:updated.length});
        cursor=span.end;
      }
      updated+=original.slice(cursor);
      const updatedBuf=Buffer.from(updated,'utf8');
      if(updatedBuf.byteLength>MAX_ARTIFACT_BYTES)throw new Error('产物文件超过 10 MiB 大小上限');
      const previews=updatedRanges.map(r=>updated.slice(Math.max(0,r.start-40),Math.min(updated.length,r.end+40)));
      const meta=await this.writeUnlocked(chatId,relative,name,dir,target,updatedBuf,storageScope,runId,false,false);
      return {...meta,replacements:located.length,previews};
    });
  }

  draftName(runId:string,filename:unknown){
    return `${RUN_DRAFTS}/${runKey(runId)}/${normalizeArtifactName(filename)}`;
  }

  private async ensureDirectory(dir:string,target:string){
    await mkdir(dir,{recursive:true});
    await this.assertExistingWithin(dir,dir);
    let current=dir;
    for(const part of path.relative(dir,target).split(path.sep).filter(Boolean)){
      current=path.join(current,part);
      try{
        await mkdir(current);
      }catch(error:any){
        if(error?.code!=='EEXIST')throw error;
      }
      await this.assertExistingWithin(dir,current);
    }
  }

  async submit(
    chatId:string,runId:string,filename:unknown,constraints:{filename?:string;extension?:string},
    prior:{name:string;digest:string}|undefined,signal:AbortSignal,
  ){
    signal.throwIfAborted();
    const sourceName=normalizeArtifactName(filename);
    const basename=path.posix.basename(sourceName);
    if(constraints.filename&&basename!==constraints.filename)throw new Error('文件名与交付要求不一致');
    if(constraints.extension&&!basename.toLowerCase().endsWith(constraints.extension.toLowerCase())){
      throw new Error('文件后缀与交付要求不一致');
    }
    const source=await this.resolveExisting(chatId,this.draftName(runId,sourceName));
    const sourceFile=await open(source,'r');
    let content:Buffer;
    try{
      const info=await sourceFile.stat();
      if(!info.isFile()||info.size>MAX_ARTIFACT_BYTES)throw new Error('交付文件无效或超过大小上限');
      const data=await readHandleBytes(sourceFile,info.size+1,0);
      if(data.length!==info.size||(await sourceFile.stat()).mtimeMs!==info.mtimeMs)throw new Error('源文件正在变化，请重新提交');
      content=data;
    }finally{
      await sourceFile.close();
    }
    const digest=createHash('sha256').update(content).digest('hex');
    const {dir,name,target}=this.resolvePath(chatId,`${RUN_DELIVERIES}/${runKey(runId)}/${sourceName}`);
    if(prior&&(prior.name!==name||prior.digest!==digest))throw new Error('交付项与已发布文件不一致');
    await this.ensureDirectory(dir,path.dirname(target));
    const temporary=path.join(path.dirname(target),'.submit-'+randomUUID()+'.tmp');
    const file=await open(temporary,'wx',0o600);
    try{
      try{
        await file.writeFile(content);
        await file.sync();
      }finally{
        await file.close();
      }
      signal.throwIfAborted();
      try{
        await link(temporary,target);
      }catch(error:any){
        if(error?.code==='EPERM'||error?.code==='EXDEV'){
          try{
            const direct=await open(target,'wx',0o600);
            try{
              await direct.writeFile(content);
              await direct.sync();
            }finally{
              await direct.close();
            }
          }catch(writeErr:any){
            if(writeErr?.code!=='EEXIST')throw writeErr;
          }
        }else if(error?.code!=='EEXIST')throw error;
      }
      const published=await this.resolveExisting(chatId,name);
      const info=await stat(published);
      if(info.size!==content.length||createHash('sha256').update(await readFile(published)).digest('hex')!==digest){
        throw new Error('交付文件与已发布内容不一致');
      }
      return {...this.meta(chatId,name,target,info.size,Math.round(info.mtimeMs)),displayName:basename,sourceName,digest};
    }finally{
      await rm(temporary,{force:true});
    }
  }

  async publishRevision(chatId:string,id:string,content:string,extension:'.md'|'.txt'='.md'){
    const filename='revision'+extension;
    await this.write(chatId,filename,content,'utf8',id);
    try{
      return await this.submit(chatId,id,filename,{extension},undefined,new AbortController().signal);
    }finally{
      const draft=await this.resolveExisting(chatId,this.draftName(id,filename)).catch(()=>undefined);
      if(draft)await rm(draft,{force:true}).catch(()=>{});
    }
  }

  async read(chatId:string,filename:unknown,options:{offset?:unknown;limit?:unknown;runId?:string;storageScope?:'draft'|'session'}={}){
    const {name,dir,target}=this.resolvePath(chatId,filename);
    const realTarget=await this.assertExistingWithin(dir,target);
    const st=await stat(realTarget);
    if(!st.isFile())throw new Error('目标不是文件');
    const rawLimit=options.limit===undefined?DEFAULT_READ_LIMIT:Number(options.limit);
    if(!Number.isFinite(rawLimit)||rawLimit<=0)throw new Error('无效读取长度');
    const limit=Math.min(MAX_READ_LIMIT,Math.trunc(rawLimit));
    const rawOffset=options.offset===undefined?0:Number(options.offset);
    if(!Number.isFinite(rawOffset)||rawOffset<0)throw new Error('无效起始偏移量');
    const rawBuf=await readFile(realTarget);
    const digest=createHash('sha256').update(rawBuf).digest('hex');
    const storageScope:'draft'|'session'=options.storageScope??(name.startsWith(`${RUN_DRAFTS}/`)?'draft':'session');
    const version=artifactVersion(storageScope,digest,options.runId);
    const text=rawBuf.toString('utf8');
    const offset=Math.min(text.length,Math.trunc(rawOffset));
    const slice=text.slice(offset,offset+limit);
    const nextOffset=offset+slice.length<text.length?offset+slice.length:null;
    return {name,path:target,previewUrl:this.previewUrl(chatId,name),mimeType:artifactMimeType(name),sizeBytes:st.size,digest,version,storageScope,offset,limit,hasMore:nextOffset!==null,nextOffset,content:slice};
  }

  async list(chatId:string,options:{includeInternal?:boolean;deliverablesOnly?:boolean;runId?:string}={}):Promise<ArtifactMeta[]>{
    const deliverablesOnly=options.deliverablesOnly===true||options.includeInternal===false;
    const includeInternal=deliverablesOnly?options.includeInternal===true:options.includeInternal!==false;
    const chatDir=this.folder(chatId);
    const dir=options.runId?this.resolvePath(chatId,`${RUN_DRAFTS}/${runKey(options.runId)}`).target:chatDir;
    let realDir:string;
    try{
      const dirStat=await lstat(dir);
      if(dirStat.isSymbolicLink())throw new Error('产物目录不允许包含符号链接');
      realDir=await this.assertExistingWithin(chatDir,dir);
    }catch(error:any){
      if(error?.code==='ENOENT')return [];
      throw error;
    }
    const out:ArtifactMeta[]=[];
    const walk=async(current:string,prefix:string)=>{
      let entries;
      try{entries=await readdir(current,{withFileTypes:true});}catch(error:any){if(error?.code==='ENOENT')return;throw error;}
      for(const entry of entries){
        if(entry.isSymbolicLink()||(!prefix&&!options.runId&&isRunDirectory(entry.name)))continue;
        if(!includeInternal&&isIgnoredSegment(entry.name))continue;
        const nextPath=path.join(current,entry.name);
        const rel=prefix?`${prefix}/${entry.name}`:entry.name;
        const lst=await lstat(nextPath);
        if(lst.isSymbolicLink())continue;
        const realNext=await realpath(nextPath);
        if(!this.isWithinRealDir(realDir,realNext))continue;
        if(lst.isDirectory())await walk(nextPath,rel);
        else if(lst.isFile()){const meta=this.meta(chatId,options.runId?this.draftName(options.runId,rel):rel,nextPath,lst.size,Math.round(lst.mtimeMs));out.push({...meta,name:rel});}
      }
    };
    await walk(dir,'');
    const sorted=out.sort((a,b)=>b.updatedAt-a.updatedAt);
    if(deliverablesOnly){
      const nonScratch=sorted.filter(item=>!item.name.replace(/\\/g,'/').replace(/^\/+/,'').startsWith('.scratch/'));
      return nonScratch.filter(item=>!isHelperScript(item.name));
    }
    return sorted;
  }

  async resolveExisting(chatId:string,filename:unknown){
    const {dir,target}=this.resolvePath(chatId,filename);
    const realTarget=await this.assertExistingWithin(dir,target);
    const st=await stat(realTarget);
    if(!st.isFile())throw new Error('目标不是文件');
    return realTarget;
  }

  async resolveAnalysisInput(chatId:string,filename:unknown,runId?:string){
    const relative=normalizeArtifactName(filename);
    if(isRunDirectory(relative.split('/')[0]))throw new Error('不可直接访问内部产物目录');
    if(runId){
      const draft=this.draftName(runId,relative);
      try{await lstat(this.resolvePath(chatId,draft).target);}
      catch(error){
        if((error as NodeJS.ErrnoException).code==='ENOENT')return this.resolveExisting(chatId,relative);
        throw error;
      }
      return this.resolveExisting(chatId,draft);
    }
    return this.resolveExisting(chatId,relative);
  }

  async resolvePreviewUrl(rawUrl:string):Promise<{filePath:string;mimeType:string}>{
    let parsed:URL;
    try{parsed=new URL(rawUrl);}catch{throw new Error('无效产物预览地址');}
    if(parsed.protocol!=='artifact:'||parsed.hostname!=='chat')throw new Error('不支持的产物协议地址');
    const segments=parsed.pathname.split('/').filter(Boolean);
    if(segments.length<2)throw new Error('产物预览路径不完整');
    const [hash,...rest]=segments;
    if(!/^[a-f0-9]{64}$/.test(hash))throw new Error('无效产物会话标识');
    const rel=normalizeArtifactName(rest.map(s=>decodeURIComponent(s)).join('/'));
    const chatDir=path.resolve(this.baseDir(),hash);
    if(path.dirname(chatDir)!==this.baseDir())throw new Error('产物目录越界');
    const filePath=path.resolve(chatDir,rel);
    if(!filePath.startsWith(chatDir+path.sep))throw new Error('产物路径越界');
    const realTarget=await this.assertExistingWithin(chatDir,filePath);
    const st=await stat(realTarget);
    if(!st.isFile())throw new Error('目标不是文件');
    return {filePath:realTarget,mimeType:artifactMimeType(rel)};
  }

  async removeChat(chatId:string){
    await rm(this.folder(chatId),{recursive:true,force:true});
  }
}
