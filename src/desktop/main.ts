import {app,BrowserWindow,Menu,WebContentsView,ipcMain,session,dialog,safeStorage,shell} from 'electron';
import {ChatImages} from './chat-images.js';
import {ToolResults} from './tool-results.js';
import {decodeChatImage} from './image-codec.js';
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
import {DownloadManager} from './downloads.js';
import {FILESYSTEM_ID,filesystemDirectory,filesystemRuntime,initializeFilesystem} from './filesystem.js';
import {initializePackageServices,packageRuntime} from './builtin-packages.js';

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
  const mcpResources=app.isPackaged?path.join(process.resourcesPath,'mcp'):path.join(root,'dist/mcp');
  const skillResources=app.isPackaged?path.join(process.resourcesPath,'skills','builtin'):path.join(root,'dist/defaults/skills');
  repository=new Repository(profile,{
    encrypt:async value=>{try{if(!await safeStorage.isAsyncEncryptionAvailable())throw new Error();return (await safeStorage.encryptStringAsync(value)).toString('base64');}catch{throw new Error('本地凭据无法加密；原文件已保留');}},
    decrypt:async value=>{try{if(!await safeStorage.isAsyncEncryptionAvailable())throw new Error();return (await safeStorage.decryptStringAsync(Buffer.from(value,'base64'))).result;}catch{throw new Error('本地凭据无法解密，请重新填写对应凭据；原文件已保留');}}
  },config=>packageRuntime(filesystemRuntime(config,process.execPath,path.join(mcpResources,'filesystem')),
    process.execPath,skillResources),path.join(__dirname,'../defaults/models.json'),true);
  await repository.load();
  const images=new ChatImages(path.join(profile,'chat-images'),bytes=>decodeChatImage(win.webContents,bytes));
  const toolResults=new ToolResults(path.join(profile,'tool-results'));
  await initializeFilesystem(repository);
  await initializePackageServices(repository);
  repository.onFailure=error=>{host?.reset();void backend?.stop().catch(()=>{});dialog.showErrorBox("Storage unavailable",error.message);};
  tabStore=new TabStore(repository);await tabStore.load();
  win=new BrowserWindow({width:1440,height:960,minWidth:980,minHeight:640,show:process.env.DV_AGENT_SMOKE!=='1',frame:false,backgroundColor:'#ffffff',webPreferences:{preload:path.join(__dirname,'panel-preload.js'),contextIsolation:true,nodeIntegration:false,sandbox:true}});
  const downloadsView=new WebContentsView({webPreferences:{preload:path.join(__dirname,'panel-preload.js'),contextIsolation:true,nodeIntegration:false,sandbox:true}});
  downloadsView.setBackgroundColor('#00000000');downloadsView.setVisible(false);win.contentView.addChildView(downloadsView);
  const imagePreviewView=new WebContentsView({webPreferences:{preload:path.join(__dirname,'panel-preload.js'),contextIsolation:true,nodeIntegration:false,sandbox:true}});
  imagePreviewView.setBackgroundColor('#00000000');imagePreviewView.setVisible(false);win.contentView.addChildView(imagePreviewView);
  let downloadsOpen=false,downloadsAnchorRight=0,downloadsHeight=140,imagePreviewOpen=false;
  const positionImagePreview=()=>{
    if(win.isDestroyed())return;
    const [w,h]=win.getContentSize();
    imagePreviewView.setBounds({x:0,y:0,width:w,height:h});
  };
  const setImagePreviewOpen=(open:boolean)=>{
    imagePreviewOpen=!!open;
    if(imagePreviewOpen){win.contentView.addChildView(imagePreviewView);positionImagePreview();imagePreviewView.setVisible(true);imagePreviewView.webContents.focus();}
    else{imagePreviewView.setVisible(false);if(!imagePreviewView.webContents.isDestroyed())imagePreviewView.webContents.send('app:event',{type:'image-preview-clear'});}
  };
  const positionDownloads=()=>{
    if(win.isDestroyed())return;
    const [w]=win.getContentSize(),width=348,height=Math.min(410,Math.max(96,downloadsHeight+24));
    const fallbackAnchor=tabs?.side?w-150:w-150;
    const anchor=downloadsAnchorRight||fallbackAnchor;
    const x=Math.max(8,Math.min(w-width-8,Math.round(anchor-width+14)));
    downloadsView.setBounds({x,y:84,width,height});
  };
  const setDownloadsOpen=(open:boolean,anchorRight?:number)=>{
    if(typeof anchorRight==='number'&&Number.isFinite(anchorRight))downloadsAnchorRight=anchorRight;
    downloadsOpen=!!open;
    if(downloadsOpen){win.contentView.addChildView(downloadsView);positionDownloads();downloadsView.setVisible(true);}
    else downloadsView.setVisible(false);
    emit();
  };
  const emit=(event:any={type:'state'})=>{
    if(quitting||win.isDestroyed())return;
    win.webContents.send('app:event',event);
    if(!downloadsView.webContents.isDestroyed())downloadsView.webContents.send('app:event',event);
  };
  const emitWindow=()=>emit({type:'window-state',maximized:win.isMaximized()});
  win.on('maximize',emitWindow);win.on('unmaximize',emitWindow);win.on('restore',emitWindow);
  tabs=new Tabs(win,tabStore,()=>{tabs.layout();emit();},id=>{
    host?.forget(id);
    if(host?.active?.target.tabId===id){host.cancel(host.active.runId);void backend.request('chat.stop').catch(()=>{});}
  },error=>dialog.showErrorBox('Tab save failed',error.message),()=>{if(downloadsOpen)win.contentView.addChildView(downloadsView);if(imagePreviewOpen)win.contentView.addChildView(imagePreviewView);},()=>{if(downloadsOpen)setDownloadsOpen(false);});
  tabs.selectionChanged=()=>{void host?.clearImages();};
  host=new DesktopHost(tabs,()=>emit(),(runId,waiting)=>{if(backend?.status==='ready')void backend.request('run.permission',{runId,waiting}).catch(()=>{});},
    id=>!!repository.publicSettings().mcp.some((config:any)=>config.id===id&&config.enabled),{
      directory:()=>app.getPath('downloads'),save:(url,filename,signal)=>downloads.savePng(url,filename,signal)
    },undefined,()=>repository.publicSettings().approvalMode==='full_access',path.join(profile,'screenshots'),images,toolResults);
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
  service=new DesktopApplication(repository,backend,()=>emit(),()=>host.reset(),id=>host.revokeMcp(id),skillResources,images,toolResults);
  const builtinTools=[
    ...browserTools.map(t=>({name:t.function.name,description:t.function.description,sourceType:'builtin',sourceLabel:t.function.name==='readImage'?'内置 · 图片':'内置 · 浏览器'})),
    {name:'skill_read',description:'按需读取已启用技能的 SKILL.md 或目录内文本资源',sourceType:'builtin',sourceLabel:'内置 · 技能'},
    {name:'tool_result_read',description:'按句柄分段读取或按关键词检索已外存的大型工具返回结果',sourceType:'builtin',sourceLabel:'内置 · 任务'},
    {name:'task_state_read',description:'读取本轮及同一对话此前的模型任务笔记',sourceType:'builtin',sourceLabel:'内置 · 任务'},
    {name:'task_state_update',description:'完整替换本轮模型任务笔记，结论仍需工具验证',sourceType:'builtin',sourceLabel:'内置 · 任务'}
  ];
  const snapshot=async()=>{
    const state=await service.snapshot();
    let running=state.running;
    if(host.active)running={...running,runId:host.active.runId,chatId:host.active.chatId,tabId:host.active.target.tabId};
    return {...state,...(development?{development:true}:{}),window:{maximized:win.isMaximized()},tabs:tabs.state(),active:tabs.active,side:tabs.side,settingsOpen:tabs.settings,running,builtinTools,
      downloads:downloads.list(),downloadsOpen,
      permission:host.permission?{id:host.permission.id,scope:host.permission.scope,detail:host.permission.detail}:null,
      backend:{status:backend.status,message:service.message}};
  };
  let knownDownloadIds=new Set<string>();
  const downloads=new DownloadManager(()=>app.getPath('downloads'),()=>{
    const list=downloads.list();
    let startedNew=false;
    for(const item of list){if(!knownDownloadIds.has(item.id)){knownDownloadIds.add(item.id);if(item.state==='progressing')startedNew=true;}}
    if(!list.length&&downloadsOpen){downloadsOpen=false;downloadsView.setVisible(false);}
    else if(startedNew){setDownloadsOpen(true);return;}
    emit();
  },file=>shell.openPath(file),file=>shell.showItemInFolder(file),message=>emit({type:'error',message}));
  const getId=(value:any)=>{if(typeof value!=='string'||value.length>100)throw new Error('无效 ID');return value;};
  const aiMethods=new Set(['model.save','model.remove','model.test','skill.toggle','skill.read','skill.remove','mcp.save','mcp.test','mcp.toggle','mcp.remove','tools.limit','execution.limits','chat.new','chat.remove','chat.compact','chat.pin','chat.list','chat.get','chat.select','run.list','run.get']);
  const downloadMethods=new Set(['state','download.cancel','download.open','download.reveal','download.clear','downloads.toggle','downloads.resize']);
  ipcMain.handle('app:invoke',async(event,method:string,args:any={})=>{
    if(quitting)return;
    const isMain=event.sender===win.webContents&&event.senderFrame===win.webContents.mainFrame;
    const isDownloads=event.sender===downloadsView.webContents&&event.senderFrame===downloadsView.webContents.mainFrame;
    const isImagePreview=event.sender===imagePreviewView.webContents&&event.senderFrame===imagePreviewView.webContents.mainFrame;
    if(!isMain&&!(isDownloads&&downloadMethods.has(method))&&!(isImagePreview&&method==='image.preview.close'))throw new Error('Untrusted caller');
    if(!args||typeof args!=='object'||Array.isArray(args))throw new Error('无效参数');
    if(method==='model.key.get'||method==='mcp.secrets.get')return service.request(method,args);
    if(method==='dev.restore'&&development)return dev?.restore()??null;
    if(method==='dev.ready'&&development)return dev?.rendererReady()??false;
    if(dev?.updating&&['chat.send','run.start','backend.restart'].includes(method))throw new Error('开发代码正在更新，请稍后重试');
    switch(method){
      case 'state':return snapshot();
      case 'tab.new':return tabs.create();
      case 'tab.select':return tabs.select(getId(args.id));
      case 'tab.close':return tabs.close(getId(args.id));
      case 'tab.menu':{
        const id=getId(args.id),tab=tabs.get(id),index=tabs.items.indexOf(tab);
        Menu.buildFromTemplate([
          {label:'在右侧新建标签页',click:()=>tabs.create('',{afterId:id})},
          {type:'separator'},
          {label:'重新加载',enabled:!!tab.url,click:()=>tabs.reload(id)},
          {label:'复制标签页',click:()=>tabs.duplicate(id)},
          {type:'separator'},
          {label:'关闭标签页',click:()=>tabs.close(id)},
          {label:'关闭其他标签页',enabled:tabs.items.length>1,click:()=>tabs.closeOthers(id)},
          {label:'关闭右侧标签页',enabled:index>=0&&index<tabs.items.length-1,click:()=>tabs.closeRight(id)}
        ]).popup({window:win});
        return;
      }
      case 'navigate':if(typeof args.url!=='string')throw new Error('无效网址');return tabs.navigate(tabs.active,args.url);
      case 'navigation':return tabs.action(String(args.action));
      case 'navigation.menu':{
        const active=tabs.items.find(t=>t.id===tabs.active);
        Menu.buildFromTemplate([
          {label:'正常加载',enabled:!!active?.url,click:()=>{if(active)tabs.reload(active.id);}},
          {label:'清除缓存加载',enabled:!!active?.url,click:()=>{if(active)void tabs.reloadClearCache(active.id);}}
        ]).popup({window:win});
        return;
      }
      case 'side':tabs.side=!!args.open;tabs.layout();emit();return;
      case 'settings':tabs.settings=!!args.open;if(tabs.settings)tabs.side=false;tabs.layout();emit();return;
      case 'window':if(args.action==='minimize')win.minimize();if(args.action==='maximize')win.isMaximized()?win.unmaximize():win.maximize();if(args.action==='close')win.close();return;
      case 'backend.restart':await service.stop();await service.start();emit();return;
      case 'permission':return host.answer(getId(args.id),String(args.choice));
      case 'approval.mode':{
        const mode=args.mode;
        if(mode!=='approval'&&mode!=='full_access')throw new Error('无效权限模式');
        await repository.editConfig(data=>{data.settings.approvalMode=mode;});
        if(mode==='full_access')host.grantPending();
        emit();return mode;
      }
      case 'chat.stop':if(host.active)host.cancel(host.active.runId);return service.request('chat.stop');
      case 'download.cancel':return downloads.cancel(getId(args.id));
      case 'download.open':return downloads.open(getId(args.id));
      case 'download.reveal':return downloads.reveal(getId(args.id));
      case 'download.clear':return downloads.clear();
      case 'downloads.toggle':return setDownloadsOpen(args.open===undefined?!downloadsOpen:!!args.open,args.anchorRight);
      case 'downloads.resize':if(Number.isFinite(args.height)){downloadsHeight=Math.max(72,Math.min(390,Number(args.height)));if(downloadsOpen)positionDownloads();}return;
    }
    if(method==='chat.send'||method==='run.start'){
      const tab=tabs.get();
      return service.request(method,{...args,tabId:tab.id,tabUrl:tab.url});
    }
    if(method==='filesystem.choose'){
      if(service.busy)throw new Error('请先停止任务');
      const config=repository.publicSettings().mcp.find(c=>c.id===FILESYSTEM_ID)!;
      const picked=await dialog.showOpenDialog(win,{title:'选择 AI 文件工作目录',defaultPath:config.directory,properties:['openDirectory']});
      if(picked.canceled)return false;
      const latest=repository.publicSettings().mcp.find(c=>c.id===FILESYSTEM_ID)!;
      await service.request('mcp.save',{value:{...latest,directory:picked.filePaths[0]}});
      return true;
    }
    if(method==='filesystem.open'){
      const config=repository.publicSettings().mcp.find(c=>c.id===FILESYSTEM_ID)!;
      const error=await shell.openPath(await filesystemDirectory(config.directory));
      if(error)throw new Error('无法打开工作目录');return true;
    }
    if(method==='skill.openDirectory'){
      const directory=await service.request('skill.directory',args);
      const error=await shell.openPath(directory);
      if(error)throw new Error(error);
      return true;
    }
    if(method==='skill.import'){
      const picked=await dialog.showOpenDialog(win,{title:'选择包含 SKILL.md 的技能目录',properties:['openDirectory']});
      if(picked.canceled)return;
      return service.request('skill.import',{directory:picked.filePaths[0]});
    }
    if(method==='image.preview.open'){
      const result=await service.request('image.preview',{...args,fullSize:true});
      if(!imagePreviewView.webContents.isDestroyed())imagePreviewView.webContents.send('app:event',{type:'image-preview',url:result.url,name:result.meta?.name});
      setImagePreviewOpen(true);
      return true;
    }
    if(method==='image.preview.close'){setImagePreviewOpen(false);return true;}
    if(method==='image.stage'||method==='image.preview')return service.request(method,args);
    if(aiMethods.has(method))return service.request(method,args,method==='mcp.test'?45000:30000);
    throw new Error('未知应用操作');
  });
  const browserSession=session.fromPartition('persist:browser');
  browserSession.setPermissionRequestHandler((_wc,_permission,callback)=>callback(false));downloads.attach(browserSession);
  win.webContents.setWindowOpenHandler(()=>({action:'deny'}));win.webContents.on('will-navigate',event=>event.preventDefault());
  win.webContents.on('before-input-event',(event,input)=>{if(tabs.shortcut(input))event.preventDefault();});win.on('resize',()=>{tabs.layout();if(downloadsOpen)positionDownloads();if(imagePreviewOpen)positionImagePreview();});
  win.on('blur',()=>{if(downloadsOpen)setDownloadsOpen(false);});
  win.on('closed',()=>{host.reset();tabs.destroy();if(!downloadsView.webContents.isDestroyed())downloadsView.webContents.close();if(!imagePreviewView.webContents.isDestroyed())imagePreviewView.webContents.close();});
  const restored={urls:[...tabStore.tabs.urls],active:tabStore.tabs.active};
  for(const url of restored.urls.length?restored.urls:[''])tabs.create(/^https?:/.test(url)?url:'');
  if(tabs.items[restored.active])tabs.select(tabs.items[restored.active].id);
  if(development)dev=await attachDevelopment({win,tabs,busy:()=>service.busy||!!host.active||!!backend.state.running,
    restartBackend:async()=>{await service.stop();await service.start();emit();}});
  await win.loadFile(path.join(__dirname,'../ui/index.html'));
  await downloadsView.webContents.loadFile(path.join(__dirname,'../ui/downloads.html'));
  await imagePreviewView.webContents.loadFile(path.join(__dirname,'../ui/image-preview.html'));
  void service.start().catch(()=>{}).finally(()=>dev?.ready());
}).catch(error=>{dialog.showErrorBox('DV-AGENT 启动失败',String(error.message));app.exit(1);});
app.on('before-quit',event=>{if(!quitting&&backend){event.preventDefault();quitting=true;host.reset();void (async()=>{await service.stop();await tabStore.save();await repository.close();})().catch(error=>dialog.showErrorBox('Data save failed',error.message)).finally(()=>app.quit());}});
app.on('window-all-closed',()=>app.quit());
