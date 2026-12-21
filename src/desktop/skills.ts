import {createHash,randomUUID} from 'node:crypto';
import {cp,lstat,mkdir,mkdtemp,readdir,readFile,realpath,rename,rm,writeFile} from 'node:fs/promises';
import path from 'node:path';
import {builtinPackages,installedSkillDirectory} from './builtin-packages.js';
import type {Repository} from './repository.js';

const digest=(value:string|Buffer)=>createHash('sha256').update(value).digest('hex');
const missing=(error:unknown)=>(error as NodeJS.ErrnoException).code==='ENOENT';
const externalRoot=(profile:string)=>path.join(profile,'skills','external');
const importedDirectory=(profile:string,id:string)=>path.join(externalRoot(profile),digest(id));

async function readOptional(file:string){
  try{return await readFile(file);}catch(error){if(!missing(error))throw error;}
}

async function replaceFile(file:string,body:Buffer|string){
  const staged=file+'.'+randomUUID()+'.tmp';
  try{await writeFile(staged,body,{flag:'wx'});await rename(staged,file);}
  finally{await rm(staged,{force:true});}
}

async function copyPackageFiles(source:string,directory:string,root=true){
  await mkdir(directory,{recursive:true});
  if(!(await lstat(directory)).isDirectory())throw new Error('无效内置技能目录');
  for(const entry of await readdir(source,{withFileTypes:true})){
    if(root&&entry.name==='SKILL.md')continue;
    const input=path.join(source,entry.name),output=path.join(directory,entry.name);
    if(entry.isDirectory())await copyPackageFiles(input,output,false);
    else if(entry.isFile()){
      const body=await readFile(input);
      const existing=await lstat(output).catch(error=>{if(!missing(error))throw error;});
      if(!existing?.isFile()||!body.equals(await readFile(output)))await replaceFile(output,body);
    }
  }
}

export async function installBuiltinSkill(directory:string,source:string){
  await mkdir(directory,{recursive:true});
  if(!(await lstat(directory)).isDirectory())throw new Error('无效内置技能目录');
  const file=path.join(directory,'SKILL.md'),version=path.join(directory,'.seed-sha256');
  const seed=await readFile(path.join(source,'SKILL.md')),seedHash=digest(seed);
  const [current,previous]=await Promise.all([readOptional(file),readOptional(version)]);
  const currentHash=current&&digest(current);
  if(currentHash===seedHash){
    if(previous?.toString()!==seedHash)await replaceFile(version,seedHash);
  }else if(!current||currentHash===previous?.toString()){
    await replaceFile(file,seed);
    await replaceFile(version,seedHash);
  }
  await copyPackageFiles(source,directory);
}

export async function installBuiltinSkills(profile:string,resources:string){
  const results=await Promise.allSettled(builtinPackages.map(pkg=>installBuiltinSkill(installedSkillDirectory(profile,pkg),path.join(resources,pkg.folder))));
  return new Set(builtinPackages.filter((_,index)=>results[index].status==='rejected').map(pkg=>pkg.id));
}

const inside=(directory:string,target:string)=>{
  const relative=path.relative(directory,target);
  return !relative||(!path.isAbsolute(relative)&&relative!=='..'&&!relative.startsWith('..'+path.sep));
};

export const sameSkillSource=(a:string,b:string)=>!path.relative(a,b);

/** Compute a deterministic SHA-256 content digest and file count for an imported skill directory. */
export async function computeSkillDigest(directory:string):Promise<{contentDigest:string;fileCount:number}>{
  const files:string[]=[];
  const walk=async(current:string)=>{
    const entries=await readdir(current,{withFileTypes:true});
    for(const entry of entries){
      const full=path.join(current,entry.name);
      if(entry.isDirectory())await walk(full);
      else if(entry.isFile())files.push(full);
    }
  };
  await walk(directory);
  const rels=files.map(f=>({full:f,rel:path.relative(directory,f).replace(/\\/g,'/')})).sort((a,b)=>a.rel.localeCompare(b.rel));
  const hash=createHash('sha256');
  for(const item of rels){
    hash.update(item.rel);
    hash.update('\0');
    hash.update(await readFile(item.full));
    hash.update('\0');
  }
  return {contentDigest:hash.digest('hex'),fileCount:rels.length};
}

export async function copyImportedSkill(profile:string,skill:{id:string;directory:string},resume=false){
  const root=externalRoot(profile);
  await mkdir(root,{recursive:true});
  const destination=importedDirectory(profile,skill.id);
  if(resume){
    try{
      if((await lstat(destination)).isDirectory()&&(await lstat(path.join(destination,'SKILL.md'))).isFile())return destination;
      throw new Error('已有技能副本无效');
    }catch(error){if(!missing(error))throw error;}
  }
  const [source,resolvedRoot]=await Promise.all([realpath(skill.directory),realpath(root)]);
  if(inside(source,resolvedRoot))throw new Error('请选择单个技能目录，不能导入技能存储目录的上级目录');
  const stage=await mkdtemp(path.join(root,'.import-'));
  try{
    const copy=path.join(stage,'content');
    await cp(source,copy,{recursive:true,force:false,errorOnExist:true,filter:async file=>{
      const entry=await lstat(file);
      if(!entry.isDirectory()&&!entry.isFile())throw new Error('技能目录包含链接或不支持的文件');
      return true;
    }});
    if(!(await lstat(path.join(copy,'SKILL.md'))).isFile())throw new Error('技能目录缺少 SKILL.md');
    const backup=path.join(stage,'previous');
    let hasBackup=false;
    try{
      await rename(destination,backup);
      hasBackup=true;
    }catch(error){
      if(!missing(error))throw error;
    }
    try{
      await rename(copy,destination);
    }catch(error){
      if(hasBackup)await rename(backup,destination).catch(()=>{});
      throw error;
    }
    return destination;
  }finally{
    await rm(stage,{recursive:true,force:true});
  }
}

const strictInside=(directory:string,target:string)=>{
  const relative=path.relative(path.resolve(directory),path.resolve(target));
  return Boolean(relative)&&!path.isAbsolute(relative)&&relative!=='..'&&!relative.startsWith('..'+path.sep);
};

export async function removeImportedSkill(profile:string,skill:{id:string;directory?:string}){
  const root=externalRoot(profile);
  const targets=new Set<string>([importedDirectory(profile,skill.id)]);
  if(skill.directory&&strictInside(root,skill.directory))targets.add(path.resolve(skill.directory));
  await Promise.all([...targets].map(target=>rm(target,{recursive:true,force:true})));
}

export async function migrateImportedSkills(repository:Repository){
  const issues:Record<string,string>=Object.create(null);
  const migrated=new Map<string,{sourceDirectory:string;directory:string}>();
  await mkdir(externalRoot(repository.directory),{recursive:true}).catch(()=>{});
  for(const skill of repository.publicSettings().skills){
    if(skill.sourceDirectory&&sameSkillSource(skill.directory,importedDirectory(repository.directory,skill.id)))continue;
    try{
      const directory=await copyImportedSkill(repository.directory,skill,true);
      migrated.set(skill.id,{sourceDirectory:skill.sourceDirectory??skill.directory,directory});
    }catch{
      issues[skill.id]='无法复制到外置技能目录，仍使用原目录';
    }
  }
  if(migrated.size)await repository.editConfig(({settings})=>{
    for(const skill of settings.skills)Object.assign(skill,migrated.get(skill.id));
  });
  return issues;
}
