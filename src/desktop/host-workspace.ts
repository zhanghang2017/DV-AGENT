import {open} from 'node:fs/promises';
import {readHandleBytes} from './io-utils.js';
import path from 'node:path';
import {MAX_ARTIFACT_BYTES,type ArtifactsStore} from './artifacts.js';
import type {ChatImages} from './chat-images.js';
import type {ResourceContext,ResourceService} from './resource-service.js';
import type {ToolResults} from './tool-results.js';
import type {WorkspaceSandbox} from './workspace-exec.js';

export interface WorkspaceHostContext {
  images?: ChatImages;
  toolResults?: ToolResults;
  artifacts?: ArtifactsStore;
  resources?: ResourceService;
  sandbox: WorkspaceSandbox;
  authorize(runId:string,scope:string,detail:string,options?:{critical?:boolean}):Promise<boolean>;
}

export interface WorkspaceActiveRun {
  runId:string;
  chatId:string;
  profileId?:string;
  controller:AbortController;
}

export const WORKSPACE_HOST_METHODS = new Set([
  'image.resolve',
  'toolResult.save',
  'toolResult.read',
  'resource.register',
  'resource.read',
  'resource.list',
  'artifact.submit',
  'artifact.write',
  'artifact.edit',
  'artifact.read',
  'artifact.list',
  'doc.resolve',
  'workspace.status',
  'workspace.exec',
]);

function resourceContextOf(active:WorkspaceActiveRun,args?:any):ResourceContext{
  return {
    profileId:typeof active.profileId==='string'?active.profileId:'',
    chatId:active.chatId,
    runId:active.runId,
    parentRunId:typeof args?.parentRunId==='string'?args.parentRunId:undefined,
  };
}

export async function handleWorkspaceHostMethod(
  ctx:WorkspaceHostContext,
  active:WorkspaceActiveRun,
  method:string,
  args:any,
):Promise<any>{
  const resCtx=resourceContextOf(active,args);
  if(method==='image.resolve'){
    if(!ctx.images||!Array.isArray(args.attachmentIds)||args.attachmentIds.length>5)throw new Error('无效图片请求');
    return Promise.all(args.attachmentIds.map((id:string)=>ctx.images!.image(active.chatId,id)));
  }
  if(method==='toolResult.save'){
    if(!ctx.toolResults)throw new Error('结果外存功能未配置');
    if(ctx.resources){
      return ctx.resources.saveToolResultIdempotent(resCtx,{
        tool:args.tool,
        content:args.content,
        callId:typeof args?.callId==='string'?args.callId:undefined,
        outputIndex:Number.isInteger(args?.outputIndex)?args.outputIndex:0,
        holderKind:args?.holderKind==='message'?'message':'run_temp',
        holderId:typeof args?.holderId==='string'&&args.holderId?args.holderId:active.runId,
      });
    }
    return ctx.toolResults.save(active.chatId,args.tool,args.content);
  }
  if(method==='toolResult.read'){
    const purpose=args?.purpose==='maintenance'||args?.purpose==='summary'?args.purpose:'agent_read';
    const formatResourceAsToolResult=(read:any,refFallback:unknown)=>({
      ref:refFallback??read.ref.resourceId,
      tool:read.descriptor.name,
      totalChars:read.totalChars??0,
      offset:read.offset??0,
      limit:read.limit??0,
      hasMore:!!read.hasMore,
      nextOffset:read.nextOffset??null,
      ...(read.matches?{matchCount:read.matches.length}:{}),
      content:read.text??'',
    });
    if(ctx.resources&&args?.resourceId){
      const read=await ctx.resources.read(resCtx,{resourceId:args.resourceId,version:args.version},{offset:args.offset,limit:args.limit,query:args.query,purpose});
      return formatResourceAsToolResult(read,args.ref);
    }
    if(!ctx.toolResults)throw new Error('结果外存功能未配置');
    let out;
    try{
      out=await ctx.toolResults.read(active.chatId,args.ref,{offset:args.offset,limit:args.limit,query:args.query});
    }catch(err:any){
      const msg=String(err?.message??err??'');
      const isNotFound=msg==='外存工具结果不存在或已过期';
      if(isNotFound&&ctx.resources&&typeof args?.ref==='string'&&args.ref.trim()){
        try{
          const read=await ctx.resources.read(resCtx,{resourceId:args.ref.trim()},{offset:args.offset,limit:args.limit,query:args.query,purpose});
          return formatResourceAsToolResult(read,args.ref.trim());
        }catch(resErr:any){
          const resMsg=String(resErr?.message??resErr??'');
          if(resMsg==='资源或指定版本不存在')throw err;
          throw resErr;
        }
      }
      throw err;
    }
    if(ctx.resources&&purpose==='agent_read'&&typeof args?.ref==='string'){
      const resolved=await ctx.resources.resolve(resCtx,{resultRef:args.ref}).catch(()=>null);
      if(resolved)await ctx.resources.touch(resCtx,resolved.resourceId,resolved.version).catch(()=>{});
    }
    return out;
  }
  if(method==='resource.register'){
    if(!ctx.resources)throw new Error('统一资源服务未配置');
    return ctx.resources.register(resCtx,args);
  }
  if(method==='resource.read'){
    if(!ctx.resources)throw new Error('统一资源服务未配置');
    const purpose=args?.purpose==='maintenance'||args?.purpose==='summary'?args.purpose:'agent_read';
    const refInput=args.ref??args;
    try{
      return await ctx.resources.read(resCtx,refInput,{offset:args.offset,limit:args.limit,query:args.query,encoding:args.encoding,refresh:args.refresh,purpose});
    }catch(err:any){
      const msg=String(err?.message??err??'');
      const hasExplicitVersion=refInput?.version!==undefined&&refInput?.version!==null;
      const rawId=typeof refInput?.resourceId==='string'?refInput.resourceId.trim():'';
      if(msg==='资源或指定版本不存在'&&!hasExplicitVersion&&rawId&&ctx.toolResults){
        try{
          return await ctx.resources.read(resCtx,{resultRef:rawId},{offset:args.offset,limit:args.limit,query:args.query,encoding:args.encoding,refresh:args.refresh,purpose});
        }catch(fbErr:any){
          const fbMsg=String(fbErr?.message??fbErr??'');
          if(fbMsg==='外存工具结果不存在或已过期'||fbMsg==='无效结果句柄')throw err;
          throw fbErr;
        }
      }
      throw err;
    }
  }
  if(method==='resource.list'){
    if(!ctx.resources)throw new Error('统一资源服务未配置');
    return {items:await ctx.resources.list(resCtx,{provider:args?.provider,limit:args?.limit})};
  }
  if(method==='artifact.submit'){
    if(!ctx.artifacts||args.scoped!==true)throw new Error('本轮产物工作区未配置');
    let targetName=args.name;
    if((!targetName||typeof targetName!=='string')&&args?.resourceRef?.resourceId&&ctx.resources){
      const desc=await ctx.resources.resolve(resCtx,args.resourceRef);
      if(desc.provider==='workspace')targetName=desc.storageRef||desc.name;
      else{
        const mat=await ctx.resources.materialize(resCtx,args.resourceRef);
        const rawB64=(mat.bytes??Buffer.alloc(0)).toString('base64');
        const written=await ctx.artifacts.write(active.chatId,desc.name,rawB64,'base64',active.runId);
        targetName=written.name;
      }
    }
    const submitted=await ctx.artifacts.submit(active.chatId,active.runId,targetName,args,args.prior,active.controller.signal);
    if(ctx.resources&&submitted?.name){
      await ctx.resources.register(resCtx,{
        provider:'workspace',
        sourceKey:`workspace:${submitted.name}`,
        name:submitted.displayName||submitted.name,
        mimeType:submitted.mimeType,
        capabilities:['read','search','preview','parse','mount','submit'],
        trustLevel:'host_generated',
        storageKind:'artifact',
        storageRef:submitted.name,
        holderKind:'delivery_receipt',
        holderId:`${active.runId}:${submitted.name}`,
      }).catch(()=>{});
    }
    return submitted;
  }
  if(method==='artifact.write'){
    if(!ctx.artifacts)throw new Error('产物工作区未配置');
    const written=await ctx.artifacts.write(
      active.chatId,
      args.name,
      args.content,
      args.encoding==='base64'?'base64':'utf8',
      args.scoped===true?active.runId:undefined,
      {append:args.append===true,createOnly:args.createOnly===true},
    );
    if(ctx.resources&&written?.name){
      await ctx.resources.register(resCtx,{
        provider:'workspace',
        sourceKey:`workspace:${written.name}`,
        name:written.displayName||written.name,
        mimeType:written.mimeType,
        capabilities:['read','search','preview','parse','mount','submit'],
        trustLevel:'host_generated',
        storageKind:'artifact',
        storageRef:written.name,
        holderKind:'run_temp',
        holderId:active.runId,
      }).catch(()=>{});
    }
    return written;
  }
  if(method==='artifact.edit'){
    if(!ctx.artifacts)throw new Error('产物工作区未配置');
    return ctx.artifacts.edit(
      active.chatId,
      args.name,
      args.edits,
      args.scoped===true?active.runId:undefined,
      {
        expectedVersion:typeof args.expectedVersion==='string'?args.expectedVersion:undefined,
        expectedDigest:typeof args.expectedDigest==='string'?args.expectedDigest:undefined,
        expectedStorageScope:args.expectedStorageScope==='draft'||args.expectedStorageScope==='session'?args.expectedStorageScope:undefined,
      },
    );
  }
  if(method==='artifact.read'){
    if(!ctx.artifacts)throw new Error('产物工作区未配置');
    if(args.scoped===true){
      try{
        return await ctx.artifacts.read(
          active.chatId,
          ctx.artifacts.draftName(active.runId,args.name),
          {offset:args.offset,limit:args.limit,runId:active.runId,storageScope:'draft'},
        );
      }
      catch(err:any){
        if(err?.code==='ENOENT'||String(err?.message||'').includes('不存在')){
          const fallback=await ctx.artifacts.read(
            active.chatId,
            args.name,
            {offset:args.offset,limit:args.limit,storageScope:'session'},
          );
          return {...fallback,fallbackToSession:true};
        }
        throw err;
      }
    }
    return ctx.artifacts.read(active.chatId,args.name,{offset:args.offset,limit:args.limit,storageScope:'session'});
  }
  if(method==='artifact.list'){
    if(!ctx.artifacts)throw new Error('产物工作区未配置');
    return ctx.artifacts.list(active.chatId,{includeInternal:args?.includeInternal===true,deliverablesOnly:args?.deliverablesOnly===true,runId:args.scoped===true?active.runId:undefined});
  }
  if(method==='doc.resolve'){
    if(args?.resourceRef?.resourceId&&ctx.resources){
      const mat=await ctx.resources.materialize(resCtx,args.resourceRef);
      if(mat.path)return {path:mat.path,resource:mat.ref};
      if(mat.bytes&&ctx.artifacts){
        const tempName=`.run-files/res-${mat.ref.resourceId.slice(0,8)}-v${mat.ref.version}-${path.basename(mat.descriptor.name)}`;
        await ctx.artifacts.write(active.chatId,tempName,mat.bytes.toString('base64'),'base64',active.runId);
        return {path:await ctx.artifacts.resolveExisting(active.chatId,ctx.artifacts.draftName(active.runId,tempName)),resource:mat.ref};
      }
    }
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
    let execArgs=args;
    if((typeof args.code!=='string'||!args.code.trim())&&typeof args.entryScript==='string'&&args.entryScript.trim()){
      const scriptPath=await artifacts.resolveAnalysisInput(active.chatId,args.entryScript.trim(),runId);
      const scriptHandle=await open(scriptPath,'r');
      try{
        const st=await scriptHandle.stat();
        if(!st.isFile()||st.size>64*1024)throw new Error('入口脚本必须是 64 KiB 以内的普通文件');
        const scriptBytes=await readHandleBytes(scriptHandle,st.size+1,null);
        execArgs={...args,code:scriptBytes.toString('utf8')};
      }finally{await scriptHandle.close();}
    }
    return ctx.sandbox.execute({
      args:execArgs,
      readInput:async input=>{
        if(input.resourceRef?.resourceId&&ctx.resources){
          const mat=await ctx.resources.materialize(resCtx,input.resourceRef);
          const bytes=mat.bytes??(mat.path?await (await import('node:fs/promises')).readFile(mat.path):Buffer.alloc(0));
          if(bytes.length>MAX_ARTIFACT_BYTES)throw new Error('分析输入必须是 10 MiB 以内的普通文件');
          return bytes;
        }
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
          const data=await readHandleBytes(file,stat.size+1,null);
          if(data.length!==stat.size)throw new Error('分析输入在读取期间发生变化');
          return data;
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
