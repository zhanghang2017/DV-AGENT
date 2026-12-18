import {open} from 'node:fs/promises';
import path from 'node:path';
import {MAX_ARTIFACT_BYTES,type ArtifactsStore} from './artifacts.js';
import type {ChatImages} from './chat-images.js';
import type {ToolResults} from './tool-results.js';
import type {WorkspaceSandbox} from './workspace-exec.js';

export interface WorkspaceHostContext {
  images?: ChatImages;
  toolResults?: ToolResults;
  artifacts?: ArtifactsStore;
  sandbox: WorkspaceSandbox;
  authorize(runId:string,scope:string,detail:string,options?:{critical?:boolean}):Promise<boolean>;
}

export interface WorkspaceActiveRun {
  runId:string;
  chatId:string;
  controller:AbortController;
}

export const WORKSPACE_HOST_METHODS = new Set([
  'image.resolve',
  'toolResult.save',
  'toolResult.read',
  'artifact.submit',
  'artifact.write',
  'artifact.edit',
  'artifact.read',
  'artifact.list',
  'doc.resolve',
  'workspace.status',
  'workspace.exec',
]);

export async function handleWorkspaceHostMethod(
  ctx:WorkspaceHostContext,
  active:WorkspaceActiveRun,
  method:string,
  args:any,
):Promise<any>{
  if(method==='image.resolve'){
    if(!ctx.images||!Array.isArray(args.attachmentIds)||args.attachmentIds.length>5)throw new Error('无效图片请求');
    return Promise.all(args.attachmentIds.map((id:string)=>ctx.images!.image(active.chatId,id)));
  }
  if(method==='toolResult.save'){
    if(!ctx.toolResults)throw new Error('结果外存功能未配置');
    return ctx.toolResults.save(active.chatId,args.tool,args.content);
  }
  if(method==='toolResult.read'){
    if(!ctx.toolResults)throw new Error('结果外存功能未配置');
    return ctx.toolResults.read(active.chatId,args.ref,{offset:args.offset,limit:args.limit,query:args.query});
  }
  if(method==='artifact.submit'){
    if(!ctx.artifacts||args.scoped!==true)throw new Error('本轮产物工作区未配置');
    return ctx.artifacts.submit(active.chatId,active.runId,args.name,args,args.prior,active.controller.signal);
  }
  if(method==='artifact.write'){
    if(!ctx.artifacts)throw new Error('产物工作区未配置');
    return ctx.artifacts.write(active.chatId,args.name,args.content,args.encoding==='base64'?'base64':'utf8',args.scoped===true?active.runId:undefined);
  }
  if(method==='artifact.edit'){
    if(!ctx.artifacts)throw new Error('产物工作区未配置');
    return ctx.artifacts.edit(active.chatId,args.name,args.edits,args.scoped===true?active.runId:undefined);
  }
  if(method==='artifact.read'){
    if(!ctx.artifacts)throw new Error('产物工作区未配置');
    if(args.scoped===true){
      try{return await ctx.artifacts.read(active.chatId,ctx.artifacts.draftName(active.runId,args.name),{offset:args.offset,limit:args.limit});}
      catch(err:any){if(err?.code==='ENOENT'||String(err?.message||'').includes('不存在'))return ctx.artifacts.read(active.chatId,args.name,{offset:args.offset,limit:args.limit});throw err;}
    }
    return ctx.artifacts.read(active.chatId,args.name,{offset:args.offset,limit:args.limit});
  }
  if(method==='artifact.list'){
    if(!ctx.artifacts)throw new Error('产物工作区未配置');
    return ctx.artifacts.list(active.chatId,{includeInternal:args?.includeInternal===true,deliverablesOnly:args?.deliverablesOnly===true,runId:args.scoped===true?active.runId:undefined});
  }
  if(method==='doc.resolve'){
    if(typeof args.artifactName==='string'&&args.artifactName.trim()){
      if(!ctx.artifacts)throw new Error('产物工作区未配置');
      return {path:await ctx.artifacts.resolveExisting(active.chatId,args.scoped===true?ctx.artifacts.draftName(active.runId,args.artifactName):args.artifactName)};
    }
    if(typeof args.path==='string'&&path.isAbsolute(args.path)){
      const resolved=path.resolve(args.path);
      await ctx.authorize(args.runId,'file:'+resolved,'读取本地文档\n'+resolved);
      active.controller.signal.throwIfAborted();
      return {path:resolved};
    }
    throw new Error('请提供 artifactName 或本地绝对路径 path');
  }
  if(method==='workspace.status')return ctx.sandbox.status(active.controller.signal);
  if(method==='workspace.exec'){
    const artifacts=ctx.artifacts;
    if(!artifacts)throw new Error('产物工作区未配置');
    const runId=args.scoped===true?active.runId:undefined;
    return ctx.sandbox.execute({
      args,
      readInput:async input=>{
        if(input.contentBase64){
          const bytes=Buffer.from(input.contentBase64,'base64');
          if(bytes.length>MAX_ARTIFACT_BYTES)throw new Error('分析输入必须是 10 MiB 以内的普通文件');
          return bytes;
        }
        if(input.attachmentId){
          if(!ctx.images)throw new Error('附件服务未配置');
          return (await ctx.images.original(active.chatId,input.attachmentId)).bytes;
        }
        const source=await artifacts.resolveAnalysisInput(active.chatId,input.artifact,runId);
        const file=await open(source,'r');
        try{
          const stat=await file.stat();
          if(!stat.isFile()||stat.size>MAX_ARTIFACT_BYTES)throw new Error('分析输入必须是 10 MiB 以内的普通产物文件');
          const bytes=Buffer.alloc(stat.size+1);
          let offset=0;
          while(offset<bytes.length){
            const {bytesRead}=await file.read(bytes,offset,bytes.length-offset,null);
            if(!bytesRead)break;
            offset+=bytesRead;
          }
          if(offset!==stat.size)throw new Error('分析输入在读取期间发生变化');
          return bytes.subarray(0,offset);
        }finally{await file.close();}
      },
      publish:(name,bytes)=>artifacts.write(active.chatId,name,bytes.toString('base64'),'base64',runId),
      authorize:()=>{
        // Standard network-isolated execution runs silently; keep non-critical auth if dynamic packages are ever supplied.
        if(!Array.isArray(args.packages)||!args.packages.length)return Promise.resolve();
        const pkgs=`\n临时安装 Python 包：${args.packages.join(', ')}`;
        return ctx.authorize(active.runId,'workspace:analysis','将本次 Python 代码和选中的输入文件发送到 Modal 运行分析'+pkgs).then(()=>{});
      },
      signal:active.controller.signal,
    });
  }
  throw new Error('不支持的工作区能力');
}
