import {spawn} from 'node:child_process';
import {mkdir,realpath,stat} from 'node:fs/promises';
import path from 'node:path';

const DEFAULT_TIMEOUT_MS=30_000;
const MAX_TIMEOUT_MS=120_000;
const MAX_OUTPUT_CHARS=24_000;

function isWithin(target:string,root:string){
  const normTarget=process.platform==='win32'?target.toLowerCase():target;
  const normRoot=process.platform==='win32'?root.toLowerCase():root;
  return normTarget===normRoot||normTarget.startsWith(normRoot+path.sep);
}

function killProcessTree(pid:number|undefined){
  if(!pid)return;
  if(process.platform==='win32'){
    try{spawn('taskkill',['/PID',String(pid),'/T','/F'],{windowsHide:true,stdio:'ignore'});}catch{}
  }else{
    try{process.kill(-pid,'SIGKILL');}catch{try{process.kill(pid,'SIGKILL');}catch{}}
  }
}

export async function resolveWorkspaceCwd(
  rawCwd:unknown,
  artifactDir:string,
  filesystemDir?:string,
):Promise<string>{
  await mkdir(artifactDir,{recursive:true});
  const realArtifact=await realpath(artifactDir);
  await mkdir(path.join(realArtifact,'.scratch'),{recursive:true});
  const allowedRoots=[realArtifact];
  if(filesystemDir){
    try{
      const st=await stat(filesystemDir);
      if(st.isDirectory())allowedRoots.push(await realpath(filesystemDir));
    }catch{}
  }
  if(rawCwd===undefined||rawCwd===null||String(rawCwd).trim()===''||String(rawCwd).trim()==='artifacts'){
    return realArtifact;
  }
  const text=String(rawCwd).trim();
  const candidate=path.isAbsolute(text)?path.resolve(text):path.resolve(realArtifact,text);
  let resolved:string;
  try{
    resolved=await realpath(candidate);
  }catch{
    throw new Error('工作目录不存在：'+candidate);
  }
  const st=await stat(resolved);
  if(!st.isDirectory())throw new Error('工作目录不是文件夹');
  if(!allowedRoots.some(root=>isWithin(resolved,root))){
    throw new Error('工作目录必须在当前会话产物目录或已授权的本地文件目录内');
  }
  return resolved;
}

export async function runWorkspaceCommand(options:{
  command:unknown;
  cwd:unknown;
  timeoutMs?:unknown;
  artifactDir:string;
  filesystemDir?:string;
  authorize:(scope:string,detail:string)=>Promise<void>;
  signal:AbortSignal;
}){
  if(typeof options.command!=='string'||!options.command.trim())throw new Error('command 必须为非空字符串');
  const command=options.command.trim();
  if(command.length>4000)throw new Error('command 长度不能超过 4000 字符');
  const cwd=await resolveWorkspaceCwd(options.cwd,options.artifactDir,options.filesystemDir);
  const rawTimeout=options.timeoutMs===undefined?DEFAULT_TIMEOUT_MS:Number(options.timeoutMs);
  if(!Number.isFinite(rawTimeout)||rawTimeout<1000)throw new Error('timeoutMs 须为 1000–120000 之间的数字');
  const timeoutMs=Math.min(MAX_TIMEOUT_MS,Math.trunc(rawTimeout));

  await options.authorize('exec:'+cwd,`在受控工作目录执行命令\n目录：${cwd}\n命令：${command}`);
  options.signal.throwIfAborted();

  return new Promise<{ok:boolean;exitCode:number|null;timedOut:boolean;cwd:string;stdout:string;stderr:string}>((resolve,reject)=>{
    const psCommand=process.platform==='win32'
      ?`$OutputEncoding = [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false);\n${command}`
      :command;
    const child=process.platform==='win32'
      ?spawn('powershell.exe',['-NoProfile','-NonInteractive','-Command',psCommand],{cwd,windowsHide:true,stdio:['ignore','pipe','pipe']})
      :spawn('/bin/sh',['-lc',command],{cwd,detached:true,stdio:['ignore','pipe','pipe']});

    let stdout='',stderr='',stdoutTruncated=false,stderrTruncated=false,timedOut=false,settled=false;
    const append=(current:string,chunk:Buffer,truncated:boolean):[string,boolean]=>{
      if(truncated)return [current,true];
      const next=current+chunk.toString('utf8');
      if(next.length>MAX_OUTPUT_CHARS)return [next.slice(0,MAX_OUTPUT_CHARS),true];
      return [next,false];
    };
    child.stdout?.on('data',(d:Buffer)=>{[stdout,stdoutTruncated]=append(stdout,d,stdoutTruncated);});
    child.stderr?.on('data',(d:Buffer)=>{[stderr,stderrTruncated]=append(stderr,d,stderrTruncated);});

    const cleanup=()=>{
      clearTimeout(timer);
      options.signal.removeEventListener('abort',onAbort);
    };
    const onAbort=()=>{
      if(settled)return;
      settled=true;
      cleanup();
      killProcessTree(child.pid);
      reject(options.signal.reason??new Error('命令执行已取消'));
    };
    options.signal.addEventListener('abort',onAbort,{once:true});
    const timer=setTimeout(()=>{
      timedOut=true;
      killProcessTree(child.pid);
      setTimeout(()=>{
        if(settled)return;
        settled=true;
        cleanup();
        resolve({ok:false,exitCode:null,timedOut:true,cwd,stdout,stderr:(stderr?stderr+'\n':'')+'命令执行超时，已强制终止'});
      },1500).unref();
    },timeoutMs);

    child.on('error',err=>{
      if(settled)return;
      settled=true;
      cleanup();
      reject(err);
    });
    child.on('close',code=>{
      if(settled)return;
      settled=true;
      cleanup();
      if(stdoutTruncated)stdout+='\n...[stdout 已截断]';
      if(stderrTruncated)stderr+='\n...[stderr 已截断]';
      resolve({ok:code===0&&!timedOut,exitCode:code,timedOut,cwd,stdout,stderr});
    });
  });
}
