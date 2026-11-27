import {app,BrowserWindow,ipcMain,session,dialog,safeStorage,shell} from 'electron';
import path from 'node:path';
import {mkdirSync,existsSync,readFileSync} from 'node:fs';
import {Repository} from './repository.js';
import {DesktopApplication} from './application.js';
import {Tabs} from './tabs.js';
import {TabStore} from './tab-store.js';
import {BackendBridge} from './backend.js';
import {DesktopHost} from './host.js';
import {browserTools} from './browser-tools.js';
import {dataDirectory} from './profile.js';
import {attachDevelopment} from './development.js';
import {FILESYSTEM_ID,filesystemDirectory,filesystemRuntime,initializeFilesystem} from './filesystem.js';

const root=app.isPackaged?app.getAppPath():path.resolve(__dirname,'../..');
const envPath=path.join(app.isPackaged?path.dirname(app.getPath('exe')):root,'.env');
if(existsSync(envPath)){
  for(const raw of readFileSync(envPath,'utf8').split(/\r?\n/)){
    const line=raw.trim();if(!line||line.startsWith('#'))continue;
    const eq=line.indexOf('=');if(eq<=0)continue;
    const key=line.slice(0,eq).trim();let val=line.slice(eq+1).trim();
    if((val.startsWith('"')&&val.endsWith('"'))||(val.startsWith("'")&&val.endsWith("'")))val=val.slice(1,-1);
    if(key&&!(key in process.env))process.env[key]=val;
  }
}
const development=!app.isPackaged&&process.env.DV_AGENT_DEV==='1'&&!!process.send;
let dev:Awaited<ReturnType<typeof attachDevelopment>>|undefined;
const profile=process.env.DV_AGENT_DATA_DIR?path.resolve(process.env.DV_AGENT_DATA_DIR):dataDirectory(root,app.getPath('exe'),app.isPackaged);
mkdirSync(profile,{recursive:true});
app.setPath('userData',profile);app.setPath('sessionData',profile);
app.setAppLogsPath(path.join(profile,'logs'));app.setPath('crashDumps',path.join(profile,'crashes'));

let win:BrowserWindow;let tabs:Tabs;let tabStore:TabStore;let backend:BackendBridge;let host:DesktopHost;let service:DesktopApplication;let repository:Repository;let quitting=false;
if(!app.requestSingleInstanceLock()){
  if(development)process.send?.({type:'dev:blocked'});
  app.exit(0);
}
app.on('second-instance',()=>{if(win&&!win.isDestroyed()){if(win.isMinimized())win.restore();win.show();win.focus();}});
app.whenReady().then(async()=>{
  repository=new Repository(profile,{
    encrypt:async value=>{try{if(!await safeStorage.isAsyncEncryptionAvailable())throw new Error();return (await safeStorage.encryptStringAsync(value)).toString('base64');}catch{throw new Error('本地凭据无法加密；原文件已保留');}},
    decrypt:async value=>{try{if(!await safeStorage.isAsyncEncryptionAvailable())throw new Error();return (await safeStorage.decryptStringAsync(Buffer.from(value,'base64'))).result;}catch{throw new Error('本地凭据无法解密，请重新填写对应凭据；原文件已保留');}}
  },config=>filesystemRuntime(config,process.execPath,app.isPackaged?path.join(process.resourcesPath,'mcp/filesystem'):path.join(root,'dist/mcp/filesystem')),path.join(__dirname,'../defaults/models.json'),true);
  await repository.load();
  await initializeFilesystem(repository);
  repository.onFailure=error=>{host?.reset();void backend?.stop().catch(()=>{});dialog.showErrorBox("Storage unavailable",error.message);};
  tabStore=new TabStore(repository);await tabStore.load();
  win=new BrowserWindow({width:1440,height:960,minWidth:980,minHeight:640,show:process.env.DV_AGENT_SMOKE!=='1',frame:false,backgroundColor:'#ffffff',webPreferences:{preload:path.join(__dirname,'panel-preload.js'),contextIsolation:true,nodeIntegration:false,sandbox:true}});
  const emit=(event:any={type:'state'})=>{if(!quitting&&win&&!win.isDestroyed())win.webContents.send('app:event',event);};
  const emitWindow=()=>emit({type:'window-state',maximized:win.isMaximized()});
  win.on('maximize',emitWindow);win.on('unmaximize',emitWindow);win.on('restore',emitWindow);
  tabs=new Tabs(win,tabStore,()=>{tabs.layout();emit();},id=>{
    host?.forget(id);
    if(host?.active?.target.tabId===id){host.cancel(host.active.runId);void backend.request('chat.stop').catch(()=>{});}
  },error=>dialog.showErrorBox('Tab save failed',error.message));
  host=new DesktopHost(tabs,()=>emit(),(runId,waiting)=>{if(backend?.status==='ready')void backend.request('run.permission',{runId,waiting}).catch(()=>{});},
    id=>!!repository.publicSettings().mcp.some((config:any)=>config.id===id&&config.enabled));
  backend=new BackendBridge({root,profile,packaged:app.isPackaged,resources:process.resourcesPath,tools:browserTools,
    config:()=>repository.runtimeConfig(),
    event:event=>{void service.event(event).catch(()=>{});emit(event);},
    changed:()=>{if(backend.status==='failed'){host.reset();if(service)void service.interrupted().catch(error=>dialog.showErrorBox('数据保存失败',error.message));}emit();},
    host:async(method,args)=>{
      if(method.startsWith('credential.')||method==='run.checkpoint')return service.host(method,args);
      const result=await host.execute(method,args);
      if(method==='run.end')await service.host(method,args);
      return result;
    }});
  service=new DesktopApplication(repository,backend,()=>emit(),()=>host.reset(),id=>host.revokeMcp(id));
  const builtinTools=[
    ...browserTools.map(t=>({name:t.function.name,description:t.function.description,sourceType:'builtin',sourceLabel:'内置 · 浏览器'})),
    {name:'skill_read',description:'按需读取已启用技能的 SKILL.md 或目录内文本资源',sourceType:'builtin',sourceLabel:'内置 · 技能'}
  ];
  const snapshot=async()=>{
    const state=await service.snapshot();
    let running=state.running;
    if(host.active)running={...running,runId:host.active.runId,chatId:host.active.chatId,tabId:host.active.target.tabId};
    return {...state,...(development?{development:true}:{}),window:{maximized:win.isMaximized()},tabs:tabs.state(),active:tabs.active,side:tabs.side,settingsOpen:tabs.settings,running,builtinTools,
      permission:host.permission?{id:host.permission.id,scope:host.permission.scope,detail:host.permission.detail}:null,
      backend:{status:backend.status,message:service.message}};
  };
  const getId=(value:any)=>{if(typeof value!=='string'||value.length>100)throw new Error('无效 ID');return value;};
  const aiMethods=new Set(['model.save','model.remove','model.test','skill.toggle','skill.read','skill.remove','mcp.save','mcp.test','mcp.toggle','mcp.remove','chat.new','chat.remove','chat.pin','chat.list','chat.get','chat.select','run.list','run.get']);
  ipcMain.handle('app:invoke',async(event,method:string,args:any={})=>{
    if(quitting)return;
    if(event.sender!==win.webContents||event.senderFrame!==win.webContents.mainFrame)throw new Error('Untrusted caller');
    if(!args||typeof args!=='object'||Array.isArray(args))throw new Error('无效参数');
    if(method==='dev.restore'&&development)return dev?.restore()??null;
    if(method==='dev.ready'&&development)return dev?.rendererReady()??false;
    if(dev?.updating&&['chat.send','run.start','backend.restart'].includes(method))throw new Error('开发代码正在更新，请稍后重试');
    switch(method){
      case 'state':return snapshot();
      case 'tab.new':return tabs.create();
      case 'tab.select':return tabs.select(getId(args.id));
      case 'tab.close':return tabs.close(getId(args.id));
      case 'navigate':if(typeof args.url!=='string')throw new Error('无效网址');return tabs.navigate(tabs.active,args.url);
      case 'navigation':return tabs.action(String(args.action));
      case 'side':tabs.side=!!args.open;tabs.layout();emit();return;
      case 'settings':tabs.settings=!!args.open;tabs.layout();emit();return;
      case 'window':if(args.action==='minimize')win.minimize();if(args.action==='maximize')win.isMaximized()?win.unmaximize():win.maximize();if(args.action==='close')win.close();return;
      case 'backend.restart':await service.stop();await service.start();emit();return;
      case 'permission':return host.answer(getId(args.id),String(args.choice));
      case 'chat.stop':if(host.active)host.cancel(host.active.runId);return service.request('chat.stop');
    }
    if(method==='chat.send'||method==='run.start')return service.request(method,{...args,tabId:tabs.active});
    if(method==='filesystem.choose'){
      if(service.busy)throw new Error('请先停止任务');
      const config=repository.publicSettings().mcp.find(c=>c.id===FILESYSTEM_ID)!;
      const picked=await dialog.showOpenDialog(win,{title:'选择 AI 文件工作目录',defaultPath:config.directory,properties:['openDirectory']});
      if(picked.canceled)return false;
      await service.request('mcp.save',{value:{...config,directory:picked.filePaths[0]}});
      return true;
    }
    if(method==='filesystem.open'){
      const config=repository.publicSettings().mcp.find(c=>c.id===FILESYSTEM_ID)!;
      const error=await shell.openPath(await filesystemDirectory(config.directory));
      if(error)throw new Error('无法打开工作目录');return true;
    }
    if(method==='skill.import'){
      const picked=await dialog.showOpenDialog(win,{title:'选择包含 SKILL.md 的技能目录',properties:['openDirectory']});
      if(picked.canceled)return;
      return service.request('skill.import',{directory:picked.filePaths[0]});
    }
    if(aiMethods.has(method))return service.request(method,args,method==='mcp.test'?45000:30000);
    throw new Error('未知应用操作');
  });
  const browserSession=session.fromPartition('persist:browser');
  browserSession.setPermissionRequestHandler((_wc,_permission,callback)=>callback(false));browserSession.on('will-download',event=>event.preventDefault());
  win.webContents.setWindowOpenHandler(()=>({action:'deny'}));win.webContents.on('will-navigate',event=>event.preventDefault());
  win.webContents.on('before-input-event',(event,input)=>{if(tabs.shortcut(input))event.preventDefault();});win.on('resize',()=>tabs.layout());
  win.on('closed',()=>{host.reset();tabs.destroy();});
  const restored={urls:[...tabStore.tabs.urls],active:tabStore.tabs.active};
  for(const url of restored.urls.length?restored.urls:[''])tabs.create(/^https?:/.test(url)?url:'');
  if(tabs.items[restored.active])tabs.select(tabs.items[restored.active].id);
  if(development)dev=await attachDevelopment({win,tabs,busy:()=>service.busy||!!host.active||!!backend.state.running,
    restartBackend:async()=>{await service.stop();await service.start();emit();}});
  await win.loadFile(path.join(__dirname,'../ui/index.html'));
  void service.start().catch(()=>{}).finally(()=>dev?.ready());
}).catch(error=>{dialog.showErrorBox('DV-AGENT 启动失败',String(error.message));app.exit(1);});
app.on('before-quit',event=>{if(!quitting&&backend){event.preventDefault();quitting=true;host.reset();void (async()=>{await service.stop();await tabStore.save();await repository.close();})().catch(error=>dialog.showErrorBox('Data save failed',error.message)).finally(()=>app.quit());}});
app.on('window-all-closed',()=>app.quit());
