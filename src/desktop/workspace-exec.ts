import {createHash,randomUUID} from 'node:crypto';
import {readFileSync} from 'node:fs';
import path from 'node:path';
import {ModalClient,NotFoundError,type App,type Image,type Sandbox} from 'modal';
import {MAX_ARTIFACT_BYTES,normalizeArtifactName} from './artifacts.js';

const APP='dv-agent-analysis';
const BASE='python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64';
const MAX_INPUT_BYTES=32*1024*1024;
const MAX_LOG_BYTES=24_000;
const MAX_FILES=8;
const PACKAGE_SPEC_RE=/^[a-z0-9][a-z0-9._-]{0,63}(?:==[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?)?$/i;
const LOCKED_REQ_RE=/^[a-z0-9_.-]+==[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?$/i;
const errorWithCode=(code:string,message:string,extra:Record<string,unknown>={})=>Object.assign(new Error(message),{code,...extra});

export type ModalCredentials={tokenId?:string;tokenSecret?:string};

/** Remove host credentials from the environment inherited by backend and MCP processes. */
export function takeModalCredentials(env:NodeJS.ProcessEnv,file:ReadonlyMap<string,string>):ModalCredentials {
  const keys=['MODAL_TOKEN_ID','MODAL_TOKEN_SECRET'] as const;
  const values=keys.map(key=>{
    const value=env[key]??file.get(key);
    delete env[key];
    return value?.trim();
  });
  return {tokenId:values[0],tokenSecret:values[1]};
}

function connect(credentials:ModalCredentials) {
  if(!credentials.tokenId||!credentials.tokenSecret)return undefined;
  // The pinned SDK reads the endpoint from this variable at construction.
  const previous=process.env.MODAL_SERVER_URL;
  process.env.MODAL_SERVER_URL='https://api.modal.com:443,https://api.modal2.com:443';
  try{
    return new ModalClient({
      tokenId:credentials.tokenId,tokenSecret:credentials.tokenSecret,environment:'main',
      maxThrottleWaitSecs:0,
      logger:{debug(){},info(){},warn(){},error(){}},
    });
  }finally{
    if(previous===undefined)delete process.env.MODAL_SERVER_URL;
    else process.env.MODAL_SERVER_URL=previous;
  }
}

function filename(raw:unknown){
  const name=normalizeArtifactName(raw);
  if(name.split('/').some(part=>part.startsWith('.')||/^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)/i.test(part))){
    throw new Error('沙箱文件名必须使用普通相对路径');
  }
  return name;
}

interface Input {resourceRef?:{resourceId:string; version?:number}; artifact?:string; attachmentId?:string; contentBase64?:string; name:string}
interface WorkspaceOptions {
  args:Record<string,unknown>;
  readInput:(input:Input)=>Promise<Buffer>;
  publish:(name:string,bytes:Buffer)=>Promise<unknown>;
  authorize:()=>Promise<void>;
  signal:AbortSignal;
}

function parseArgs(args:WorkspaceOptions['args']){
  if('command' in args||'cwd' in args)throw errorWithCode('WORKSPACE_CONTRACT_CHANGED','workspace_exec 使用 code、inputs、outputs 执行 Python 沙箱分析');
  if(typeof args.code!=='string'||!args.code.trim()||Buffer.byteLength(args.code)>64*1024)throw new Error('code 必须是非空 Python 源码，最多 64 KiB');
  const rawInputs=args.inputs??[],rawOutputs=args.outputs??[];
  if(!Array.isArray(rawInputs)||!Array.isArray(rawOutputs)||rawInputs.length>MAX_FILES||rawOutputs.length>MAX_FILES)throw new Error('输入与输出各最多 8 个文件');
  const inputs=rawInputs.map((item:Input):Input=>{
    const hasResourceRef=Boolean(item?.resourceRef&&typeof item.resourceRef==='object'&&typeof item.resourceRef.resourceId==='string'&&item.resourceRef.resourceId.trim());
    const sources=[hasResourceRef,typeof item?.artifact==='string',typeof item?.attachmentId==='string',typeof item?.contentBase64==='string'].filter(Boolean).length;
    if(!item||typeof item!=='object'||sources!==1)throw new Error('每个输入须指定 resourceRef、artifact、attachmentId 或技能文件之一');
    return {resourceRef:hasResourceRef?item.resourceRef:undefined,artifact:item.artifact,attachmentId:item.attachmentId,contentBase64:item.contentBase64,name:filename(item.name)};
  });
  const outputs=rawOutputs.map(filename);
  for(const names of [inputs.map(item=>item.name),outputs]){
    if(new Set(names.map(name=>name.toLowerCase())).size!==names.length)throw new Error('沙箱文件名不得重复');
  }
  const timeoutMs=args.timeoutMs??30_000;
  if(typeof timeoutMs!=='number'||!Number.isInteger(timeoutMs)||timeoutMs<1000||timeoutMs>120_000)throw new Error('timeoutMs 须为 1000–120000 之间的整数');
  const rawPackages=args.packages??[];
  if(!Array.isArray(rawPackages)||rawPackages.length>MAX_FILES)throw new Error('packages 最多指定 8 个额外 Python 包');
  const packages=rawPackages.map(item=>{
    if(typeof item!=='string'||!PACKAGE_SPEC_RE.test(item.trim()))throw new Error('packages 仅允许合法的 PyPI 包名（可选 ==version）');
    const [name,version]=item.trim().split('==');
    const normalized=name.toLowerCase().replace(/[._-]+/g,'-');
    return version?`${normalized}==${version}`:normalized;
  });
  return {code:args.code,inputs,outputs,packages:[...new Set(packages)].sort(),timeoutMs};
}

// The SDK stages the files before Python runs. The trusted launcher seals inputs
// and drops privileges before executing model-provided code.
const RUN_CODE=`
import ctypes, os, resource, sys

for directory, _, names in os.walk("/inputs"):
    os.chown(directory, 0, 0)
    os.chmod(directory, 0o555)
    for name in names:
        filename = os.path.join(directory, name)
        os.chown(filename, 0, 0)
        os.chmod(filename, 0o444)
os.chown("/work", 65532, 65532)
os.chmod("/work", 0o700)
os.setgroups([])
resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))
resource.setrlimit(resource.RLIMIT_FSIZE, (64 * 1024 * 1024,) * 2)
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
os.setgid(65532)
os.setuid(65532)
if ctypes.CDLL(None, use_errno=True).prctl(38, 1, 0, 0, 0) != 0:
    raise OSError(ctypes.get_errno(), "Unable to set no_new_privs")
os.chdir("/work")
os.execve(sys.executable, [sys.executable, "-IBu", "/inputs/.dv-code.py"], {
    "HOME": "/work", "TMPDIR": "/work", "MPLCONFIGDIR": "/work/.matplotlib",
    "MPLBACKEND": "Agg", "OPENBLAS_NUM_THREADS": "1", "PATH": "/usr/local/bin:/usr/bin:/bin",
})
`;

// Resolve every component relative to a directory descriptor, without following symlinks.
const EXPORT_FILE=`
import os, stat, sys
fd = os.open("/work", os.O_DIRECTORY | os.O_NOFOLLOW)
parts = sys.argv[1].split("/")
for part in parts[:-1]:
    next_fd = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    os.close(fd)
    fd = next_fd
with os.fdopen(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as output:
    info = os.fstat(output.fileno())
    limit = int(sys.argv[2])
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 65532 or info.st_nlink != 1:
        raise ValueError("Expected a regular output file owned by the script user")
    if info.st_size > limit:
        raise ValueError("Output exceeds the size limit")
    data = output.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Output exceeds the size limit")
    sys.stdout.buffer.write(data)
`;

const DEFAULT_REQUIREMENTS=path.join(__dirname,'../defaults/analysis-sandbox/requirements.txt');
const sandboxError=(message:string)=>errorWithCode('SANDBOX_UNAVAILABLE',message);

function until<T>(operation:Promise<T>,signal:AbortSignal):Promise<T> {
  return new Promise((resolve,reject)=>{
    const cancel=()=>reject(signal.reason);
    operation.then(resolve,reject).finally(()=>signal.removeEventListener('abort',cancel));
    signal.addEventListener('abort',cancel,{once:true});
    if(signal.aborted)cancel();
  });
}

async function capture(stream:ReadableStream<Uint8Array>,limit:number) {
  const reader=stream.getReader(),chunks:Buffer[]=[];
  let length=0,truncated=false;
  try {
    for(;;) {
      const {value,done}=await reader.read();
      if(done)break;
      const available=limit-length;
      if(value.length>available)truncated=true;
      if(available>0) {
        const chunk=Buffer.from(value.subarray(0,available));
        chunks.push(chunk);
        length+=chunk.length;
      }
    }
  } finally {
    reader.releaseLock();
  }
  return {bytes:Buffer.concat(chunks,length),truncated};
}

async function run(sandbox:Sandbox,argv:string[],signal:AbortSignal,outputLimit=MAX_LOG_BYTES) {
  signal.throwIfAborted();
  const proc=await until(sandbox.exec(argv,{mode:'binary'}),signal);
  const [code,stdout,stderr]=await until(Promise.all([
    proc.wait(),capture(proc.stdout,outputLimit),capture(proc.stderr,MAX_LOG_BYTES),
  ]),signal);
  return {code,stdout,stderr};
}

type Ready={app:App;image:Image};
type ModalServices=Pick<ModalClient,'apps'|'images'|'sandboxes'>;
const modalReady={available:true,message:'Modal 分析环境已就绪'};
const modalPreparing={available:false,message:'Modal 分析环境正在初始化'};
const modalUnconfigured={available:false,message:'请配置 MODAL_TOKEN_ID 和 MODAL_TOKEN_SECRET。'};
const modalDisabled={available:false,message:'已在 AI 设置中关闭 Modal 沙箱，如需使用请先开启。'};

export class WorkspaceSandbox {
  private enabled=true;
  private setup?:Promise<void>;
  private cached?:{value:Ready;expires:number};
  private lookup?:Promise<Ready>;
  private extensionBuilds=new Map<string,Promise<Image>>();
  private prepared?:{available:boolean;message:string};

  constructor(private client?:ModalServices,private requirementsPath=DEFAULT_REQUIREMENTS,private changed=()=>{}){}

  get preparationStatus(){
    if(!this.enabled)return modalDisabled;
    if(!this.client)return modalUnconfigured;
    return this.setup?modalPreparing:this.prepared;
  }

  reconfigure(credentials:ModalCredentials,enabled=true){
    this.enabled=enabled;
    this.cached=undefined;
    this.lookup=undefined;
    this.extensionBuilds=new Map();
    this.prepared=undefined;
    this.client=enabled?connect(credentials):undefined;
    this.changed();
  }

  manifest() {
    const requirements=readFileSync(this.requirementsPath,'utf8').trim().split(/\s+/);
    if(!requirements.every(line=>LOCKED_REQ_RE.test(line))){
      throw new Error('分析依赖清单格式无效');
    }
    const commands=[
      'RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-cjk fontconfig && rm -rf /var/lib/apt/lists/* && fc-cache -f',
      'RUN python -m pip install --no-cache-dir --only-binary=:all: --no-deps '+requirements.join(' ')+' && python -m pip check',
      'RUN mkdir -m 755 /inputs /work',
    ];
    const hash=createHash('sha256').update(JSON.stringify([BASE,commands])).digest('hex').slice(0,16);
    return {commands,name:`${APP}:dv-agent-analysis-v2-${hash}`};
  }

  private async resolveExecutionImage(app:App,baseImage:Image,packages:string[],signal:AbortSignal):Promise<Image> {
    if(!packages.length)return baseImage;
    const client=this.client!;
    const {name:baseName}=this.manifest();
    const extHash=createHash('sha256').update(JSON.stringify([baseName,packages])).digest('hex').slice(0,16);
    const extName=`${APP}:dv-agent-analysis-ext-${extHash}`;
    signal.throwIfAborted();
    const builds=this.extensionBuilds;
    let pending=builds.get(extName);
    if(!pending){
      pending=(async()=>{
        try{
          return await client.images.fromName(extName);
        }catch(error){
          if(!(error instanceof NotFoundError))throw error;
          const extended=await baseImage.dockerfileCommands([
            'RUN python -m pip install --no-cache-dir --only-binary=:all: '+packages.join(' ')+' && python -m pip check',
          ]).build(app);
          await extended.publish(extName);
          return extended;
        }
      })().finally(()=>builds.delete(extName));
      builds.set(extName,pending);
    }
    try{
      return await until(pending,signal);
    }catch(error){
      signal.throwIfAborted();
      throw errorWithCode('MODAL_IMAGE_PREP_FAILED','Modal 扩展依赖镜像准备失败，请检查包名、版本和网络后重试。');
    }
  }

  private async ready(signal:AbortSignal):Promise<Ready> {
    signal.throwIfAborted();
    if(!this.enabled)throw sandboxError(modalDisabled.message);
    const client=this.client;
    if(!client)throw sandboxError(modalUnconfigured.message);
    if(this.setup)throw sandboxError(modalPreparing.message);
    if(this.cached&&Date.now()<this.cached.expires)return this.cached.value;
    this.lookup??=(async()=>{
      const {name}=this.manifest();
      const app=await client.apps.fromName(APP);
      const image=await client.images.fromName(name);
      const value={app,image};
      this.cached={value,expires:Date.now()+30_000};
      return value;
    })().finally(()=>{this.lookup=undefined;});
    try{
      return await until(this.lookup,AbortSignal.any([signal,AbortSignal.timeout(5000)]));
    }catch(error){
      signal.throwIfAborted();
      if(error instanceof NotFoundError){
        this.prepared=undefined;
        throw sandboxError('Modal 分析镜像尚未就绪，请重新打开 AI。');
      }
      throw sandboxError('无法连接 Modal 分析环境，请检查凭据、工作区权限和网络。');
    }
  }

  async status(signal:AbortSignal){
    try{
      await this.ready(signal);
      return modalReady;
    }catch(error){
      signal.throwIfAborted();
      return {available:false,message:(error as Error).message};
    }
  }

  initialize():Promise<void>{
    if(!this.enabled)return Promise.resolve();
    if(this.setup)return this.setup;
    const client=this.client;
    if(!client)return Promise.reject(sandboxError(modalUnconfigured.message));
    if(this.prepared?.available)return Promise.resolve();
    this.setup=(async()=>{
      try{
        const {commands,name}=this.manifest();
        const app=await client.apps.fromName(APP,{createIfMissing:true});
        let image:Image;
        try{
          image=await client.images.fromName(name);
        }catch(error){
          if(!(error instanceof NotFoundError))throw error;
          image=await client.images.fromRegistry(BASE).dockerfileCommands(commands).build(app);
          await image.publish(name);
        }
        this.cached={value:{app,image},expires:Date.now()+30_000};
        this.prepared=modalReady;
      }catch{
        this.cached=undefined;
        this.prepared={available:false,message:'Modal 初始化失败，请检查凭据、工作区权限、网络和镜像构建状态。'};
        throw sandboxError(this.prepared.message);
      }
    })().finally(()=>{this.setup=undefined;this.changed();});
    this.changed();
    return this.setup;
  }

  private async terminate(sandbox:Sandbox){
    try{
      await until(sandbox.terminate(),AbortSignal.timeout(5000));
    }catch{
      // The server-side lifetime still applies after disconnection.
    }finally{
      sandbox.detach();
    }
  }

  async execute(options:WorkspaceOptions){
    const {code,inputs,outputs,packages,timeoutMs}=parseArgs(options.args);
    const {app,image:baseImage}=await this.ready(options.signal);
    await options.authorize();
    options.signal.throwIfAborted();
    const client=this.client!;
    const name=APP+'-'+randomUUID();
    const timeout=AbortSignal.timeout(timeoutMs);
    const signal=AbortSignal.any([options.signal,timeout]);
    let sandbox:Sandbox|undefined;
    let creation:Promise<Sandbox>|undefined;
    try{
      const image=await this.resolveExecutionImage(app,baseImage,packages,signal);
      let total=0;
      const staged=[];
      for(const input of inputs){
        signal.throwIfAborted();
        const bytes=await until(options.readInput(input),signal);
        total+=bytes.length;
        if(total>MAX_INPUT_BYTES)throw new Error('沙箱输入总量超过 32 MiB');
        staged.push({name:input.name,bytes});
      }
      signal.throwIfAborted();
      creation=client.sandboxes.create(app,image,{
        name,blockNetwork:true,runtime:'gvisor',timeoutMs:Math.ceil(timeoutMs/1000)*1000+15_000,
        cpu:1,cpuLimit:1,memoryMiB:1024,memoryLimitMiB:1024,
      });
      sandbox=await until(creation,signal);
      for(const file of [{name:'.dv-code.py',bytes:Buffer.from(code)},...staged]){
        signal.throwIfAborted();
        const remote='/inputs/'+file.name;
        await until(sandbox.filesystem.makeDirectory(path.posix.dirname(remote)),signal);
        signal.throwIfAborted();
        await until(sandbox.filesystem.writeBytes(file.bytes,remote),signal);
      }
      const execution=await run(sandbox,['python','-I','-c',RUN_CODE],signal);
      const result={ok:execution.code===0,exitCode:execution.code,timedOut:false,
        stdout:execution.stdout.bytes.toString('utf8')+(execution.stdout.truncated?'\n[stdout 已截断]':''),
        stderr:execution.stderr.bytes.toString('utf8')+(execution.stderr.truncated?'\n[stderr 已截断]':'')};
      if(!result.ok)return {...result,effectState:'none'};

      const files:Array<{name:string;bytes:Buffer}>=[];
      for(const output of outputs){
        const file=await run(sandbox,['python','-I','-c',EXPORT_FILE,output,String(MAX_ARTIFACT_BYTES)],signal,MAX_ARTIFACT_BYTES);
        if(file.code!==0||file.stdout.truncated){
          return {
            ...result,
            ok:false,
            effectState:'none',
            errorCode:'WORKSPACE_EXPORT_FAILED',
            stderr:`${result.stderr?result.stderr+'\n':''}无法导出沙箱文件 ${output}：文件不存在、路径不安全或超过大小上限`,
          };
        }
        files.push({name:output,bytes:file.stdout.bytes});
      }
      signal.throwIfAborted();
      const artifacts=[];
      for(const file of files){
        options.signal.throwIfAborted();
        try{artifacts.push(await options.publish(file.name,file.bytes));}
        catch(error){
          return {...result,ok:false,artifacts,effectState:artifacts.length?'partial':'none',
            stderr:`发布 ${file.name} 失败：${(error as Error).message}`};
        }
      }
      return {...result,artifacts};
    }catch(error){
      options.signal.throwIfAborted();
      if(timeout.aborted)return {ok:false,exitCode:null,timedOut:true,stdout:'',stderr:'Modal 分析已超时，未导出结果',effectState:'none'};
      if(creation&&!(error instanceof Error&&'code' in error&&error.code==='WORKSPACE_EXPORT_FAILED')){
        // SDK errors may carry transport metadata. Report a fixed message to the caller.
        throw errorWithCode('MODAL_EXEC_FAILED','Modal 沙箱操作失败，请检查分析环境和网络后重试。',{effectState:'none'});
      }
      if(!creation&&error instanceof Error){
        const err=error as Error&{code?:string;executionStarted?:boolean;effectState?:string};
        if(err.executionStarted===undefined)err.executionStarted=false;
        if(err.effectState===undefined)err.effectState='none';
        if(typeof err.code!=='string')err.code='INVALID_ARGUMENT';
      }
      throw error;
    }finally{
      if(sandbox)await this.terminate(sandbox);
      else if(creation){
        // A canceled or ambiguous create can still leave a running sandbox.
        void creation.then(
          late=>this.terminate(late),
          async()=>{
            try{await this.terminate(await client.sandboxes.fromName(APP,name));}
            catch{/* The server-side lifetime bounds any sandbox not found here. */}
          },
        ).catch(()=>{});
      }
    }
  }
}

export function createWorkspaceSandbox(credentials:ModalCredentials,changed?:()=>void) {
  return new WorkspaceSandbox(connect(credentials),undefined,changed);
}
