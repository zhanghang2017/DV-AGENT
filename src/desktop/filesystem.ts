import path from 'node:path';
import {access,mkdir,realpath,stat} from 'node:fs/promises';
import {constants} from 'node:fs';
import type {Repository} from './repository.js';

export const FILESYSTEM_ID='builtin-filesystem';
export async function filesystemDirectory(value:unknown){
  if(typeof value!=='string'||!path.isAbsolute(value)||value.includes('\0'))throw new Error('请选择有效的工作目录');
  try{
    const directory=await realpath(value);
    if(!(await stat(directory)).isDirectory())throw new Error();
    await access(directory,constants.R_OK|constants.W_OK);
    return directory;
  }catch{throw new Error('工作目录不存在或无法读写，请重新选择目录');}
}
export async function initializeFilesystem(repository:Repository){
  if(repository.publicSettings().mcp.some(c=>c.id===FILESYSTEM_ID))return;
  const directory=path.join(repository.directory,'workspace');
  await mkdir(directory,{recursive:true});
  await repository.editConfig(data=>{
    if(!data.settings.mcp.some(c=>c.id===FILESYSTEM_ID))data.settings.mcp.unshift({id:FILESYSTEM_ID,name:'本地文件',type:'builtin',provider:'filesystem',directory,enabled:false});
  });
}
export function filesystemRuntime(config:any,executable:string,resources:string){
  return {...config,mcp:config.mcp.map((server:any)=>server.provider==='filesystem'?{
    ...server,type:'stdio',command:executable,args:[path.join(resources,'server.mjs'),'--confine-roots','--',server.directory],
    runtimeEnv:{ELECTRON_RUN_AS_NODE:'1'},credentialKeys:[],requiredDirectory:server.directory
  }:server)};
}
