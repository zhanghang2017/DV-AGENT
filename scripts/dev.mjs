import {spawn} from 'node:child_process';
import {createHash} from 'node:crypto';
import {cp,mkdir,readdir,readFile,rm} from 'node:fs/promises';
import {createRequire} from 'node:module';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import ts from 'typescript';
import {buildMcp} from './build-mcp.mjs';

const root=fileURLToPath(new URL('../',import.meta.url));
process.chdir(root);
const require=createRequire(import.meta.url);
const log=message=>console.log(`[dev] ${message}`);
const format=diagnostics=>ts.formatDiagnosticsWithColorAndContext(diagnostics,{
  getCanonicalFileName:name=>name,getCurrentDirectory:()=>root,getNewLine:()=> '\n'
});
let child,ready=false,restarting=false,stopping=false,view,sequence=0,waiting=0,poll,timer,exitTimer,scanning=false;
let pending={},outstanding=new Map();

async function files(directory,accept){
  const result=[];
  for(const entry of await readdir(directory,{withFileTypes:true}).catch(error=>{if(error.code==='ENOENT')return [];throw error;})){
    if(entry.isSymbolicLink()||['__pycache__','.venv','node_modules'].includes(entry.name))continue;
    const file=path.join(directory,entry.name);
    if(entry.isDirectory())result.push(...await files(file,accept));
    else if(accept(file))result.push(file);
  }
  return result;
}
async function snapshot(){
  const groups=await Promise.all([
    files('src',file=>file.endsWith('.ts')||(file.startsWith(path.join('src','defaults')+path.sep)&&/\.(?:md|mjs|cjs|json|cts)$/.test(file))),
    files('src/ui',()=>true),
    files('packages/ai',file=>file.endsWith('.py'))
  ]);
  groups[0].push('tsconfig.json');
  const result=new Map();
  for(const [index,group] of groups.entries())for(const file of group){
    try{result.set(file,{kind:['desktop','ui','python'][index],hash:createHash('sha256').update(await readFile(file)).digest('hex')});}
    catch(error){if(error.code!=='ENOENT')throw error;}
  }
  return result;
}
async function compile(){
  const config=ts.readConfigFile('tsconfig.json',ts.sys.readFile);
  if(config.error){console.error(format([config.error]));return false;}
  const parsed=ts.parseJsonConfigFileContent(config.config,ts.sys,root,{noEmitOnError:true});
  if(parsed.errors.length){console.error(format(parsed.errors));return false;}
  const program=ts.createProgram(parsed.fileNames,parsed.options);
  const diagnostics=ts.getPreEmitDiagnostics(program);
  if(diagnostics.length)console.error(format(diagnostics));
  if(diagnostics.some(item=>item.category===ts.DiagnosticCategory.Error))return false;
  const emitted=program.emit();
  if(emitted.diagnostics.length)console.error(format(emitted.diagnostics));
  if(emitted.emitSkipped)return false;
  // Deleted sources must not leave executable modules in the output tree.
  for(const file of await files('dist/desktop',file=>file.endsWith('.js'))){
    const source=path.join('src',path.relative('dist',file)).replace(/\.js$/,'.ts');
    if(!ts.sys.fileExists(source))await rm(file,{force:true});
  }
  return true;
}
async function assets(){
  await rm('dist/ui',{recursive:true,force:true,maxRetries:5,retryDelay:100});
  await cp('src/ui','dist/ui',{recursive:true});
  await mkdir('dist/defaults',{recursive:true});
  await cp('src/defaults','dist/defaults',{recursive:true,filter:file=>!/\.(?:ts|cts)$/.test(file)});
  await buildMcp();
  await mkdir('dist/ui/vendor',{recursive:true});
  await cp('node_modules/marked/lib/marked.esm.js','dist/ui/vendor/marked.esm.js');
  await cp('node_modules/dompurify/dist/purify.es.mjs','dist/ui/vendor/purify.es.mjs');
}
function send(message){
  if(!child?.connected)return;
  child.send(message,error=>{if(error&&!stopping)console.error('[dev] IPC:',error.message);});
}
function dispatch(){
  if(!ready||stopping||!Object.keys(pending).length)return;
  const update={...pending,sequence:++sequence};pending={};outstanding.set(sequence,update);
  log(`正在应用更新：${['desktop','ui','python'].filter(kind=>update[kind]).join(', ')}。`);
  send({type:'dev:update',...update});
}
function acknowledge(number){for(const key of outstanding.keys())if(key<=number)outstanding.delete(key);}
function launch(){
  if(stopping)return;
  ready=false;restarting=false;
  const env={...process.env,DV_AGENT_DEV:'1'};delete env.ELECTRON_RUN_AS_NODE;delete env.DV_AGENT_SMOKE;
  child=spawn(require('electron'),['.'],{cwd:root,env,stdio:['inherit','inherit','inherit','ipc']});
  const launched=child;
  const startup=setTimeout(()=>{console.error('[dev] 应用启动超时，请检查终端错误。');shutdown(1);},45000);
  child.on('message',message=>{
    if(!message||typeof message!=='object')return;
    if(message.type==='dev:boot')send({type:'dev:initialize',view});
    if(message.type==='dev:blocked'){
      console.error('[dev] 此数据目录已有 DV-AGENT 实例，请正常退出已有实例后再运行 npm run dev。');shutdown(1);
    }
    if(message.type==='dev:ready'){
      clearTimeout(startup);ready=true;view=undefined;
      for(const update of outstanding.values())for(const kind of ['desktop','ui','python'])if(update[kind])pending[kind]=true;
      outstanding.clear();log(`开发模式已就绪 (Electron PID ${launched.pid})。保存源码后自动更新。`);dispatch();
    }
    if(message.type==='dev:waiting'&&waiting!==message.sequence){waiting=message.sequence;log('AI 任务进行中，代码更新将在任务结束或停止后应用。');}
    if(message.type==='dev:applied'){
      acknowledge(message.sequence);
      if(message.error)console.error('[dev] 更新失败：',message.error);
      else log('代码更新已应用。');
    }
    if(message.type==='dev:restarting'){
      acknowledge(message.sequence);view=message.view;ready=false;restarting=true;log('编译完成，正在正常重启 Electron…');
      clearTimeout(exitTimer);exitTimer=setTimeout(()=>{console.error('[dev] Electron 重启前退出超时。');shutdown(1);},20000);
    }
  });
  child.once('error',error=>{clearTimeout(startup);console.error('[dev] 无法启动 Electron：',error.message);shutdown(1);});
  child.once('exit',(code,signal)=>{
    clearTimeout(startup);clearTimeout(exitTimer);child=undefined;ready=false;
    if(restarting&&!stopping&&code===0){launch();return;}
    if(!stopping&&code!==0)console.error(`[dev] Electron 退出：${code??signal}`);
    finish(stopping?(process.exitCode??0):(code??1));
  });
}
function finish(code){
  stopping=true;clearInterval(poll);clearTimeout(timer);clearTimeout(exitTimer);process.exitCode=code;
}
function shutdown(code=0){
  if(stopping)return;
  finish(code);
  if(!child)return;
  log('正在保存数据并关闭应用…');send({type:'dev:quit'});
  exitTimer=setTimeout(()=>{
    console.error('[dev] 正常退出超时，正在清理开发子进程。');process.exitCode=1;
    if(process.platform==='win32'){
      const killer=spawn('taskkill',['/PID',String(child.pid),'/T','/F'],{stdio:'ignore',windowsHide:true});
      killer.on('error',()=>child?.kill());
    }else child.kill('SIGKILL');
  },20000);
}
process.on('SIGINT',()=>shutdown());process.on('SIGTERM',()=>shutdown());
try{
  let previous=await snapshot();
  const initial=await compile();
  if(initial){await assets();launch();}else log('编译失败，等待源码修复后自动启动。');
  let changes={};
  async function update(){
    if(stopping||scanning)return;
    scanning=true;
    try{
      const current=await snapshot();
      for(const file of new Set([...previous.keys(),...current.keys()])){
        if(previous.get(file)?.hash!==current.get(file)?.hash)changes[(current.get(file)??previous.get(file)).kind]=true;
      }
      previous=current;
      if(Object.keys(changes).length){clearTimeout(timer);timer=setTimeout(()=>{void rebuild();},250);}
    }catch(error){console.error('[dev] 监听失败：',error.message);}
    finally{scanning=false;}
  }
  async function rebuild(){
    if(stopping)return;
    if(scanning){timer=setTimeout(()=>{void rebuild();},100);return;}
    scanning=true;
    const changed=changes;changes={};
    try{
      if(changed.desktop){
        log('检测到 Electron 源码变化，正在编译…');
        if(!await compile()){delete changed.desktop;log('编译失败，保留当前应用；修复后自动重试。');}
        else log('TypeScript 编译成功。');
      }
      if(changed.ui)await assets();
      if(!child){
        // A failed first compilation is recovered without rerunning the command.
        if(changed.desktop){await assets();launch();}
      }else{
        for(const kind of ['desktop','ui','python'])if(changed[kind])pending[kind]=true;
        dispatch();
      }
    }catch(error){console.error('[dev] 更新失败：',error.message);}
    finally{scanning=false;}
  }
  if(!stopping)poll=setInterval(()=>{void update();},500);
}catch(error){console.error('[dev] 启动失败：',error.message);shutdown(1);}
