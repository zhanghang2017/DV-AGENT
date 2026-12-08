import {app,BrowserWindow,Menu,WebContentsView,ipcMain,session,dialog,safeStorage,shell} from 'electron';
import {ChatImages} from './chat-images.js';
import {ToolResults} from './tool-results.js';
import {decodeChatImage} from './image-codec.js';
import path from 'node:path';
import {mkdirSync,existsSync,readFileSync} from 'node:fs';
import {Repository} from './repository.js';
import {DesktopApplication} from './application.js';
import {Tabs,isInternalUrl} from './tabs.js';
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
  const createOverlay=()=>{
    const view=new WebContentsView({webPreferences:{preload:path.join(__dirname,'panel-preload.js'),contextIsolation:true,nodeIntegration:false,sandbox:true}});
    view.setBackgroundColor('#00000000');view.setVisible(false);win.contentView.addChildView(view);
    return view;
  };
  const downloadsView=createOverlay();
  const omniboxView=createOverlay();
  const findView=createOverlay();
  const bookmarkView=createOverlay();
  const browserMenuView=createOverlay();
  const imagePreviewView=createOverlay();
  let downloadsOpen=false,downloadsAnchorRight=0,downloadsHeight=140,imagePreviewOpen=false,omniboxOpen=false;
  let findOverlayOpen=false,bookmarkOpen=false,bookmarkAnchorRight=0,browserMenuOpen=false,browserMenuAnchorRight=0;
  let omniboxBounds={x:120,y:84,width:520,height:320};
  let aiFloatWin:BrowserWindow|undefined,aiFloatPinned=true;
  const bookmarkedUrls=new Set<string>();
  const syncBookmarkedUrls=async()=>{
    const res=await repository.call('bookmarkList',{}).catch(()=>({items:[]}));
    bookmarkedUrls.clear();
    for(const item of res?.items??[])if(typeof item.url==='string')bookmarkedUrls.add(item.url);
  };
  await syncBookmarkedUrls();
  const positionFind=()=>{
    if(win.isDestroyed())return;
    const [w]=win.getContentSize(),sideW=tabs?.side?400:0,width=360;
    const x=Math.max(8,w-sideW-width-16);
    findView.setBounds({x,y:94,width,height:58});
  };
  const setFindOverlayOpen=(open:boolean)=>{
    findOverlayOpen=!!open;
    tabs?.setFindOpen(findOverlayOpen);
    if(findOverlayOpen){setOmniboxOpen(false);setBookmarkOpen(false);setBrowserMenuOpen(false);win.contentView.addChildView(findView);positionFind();findView.setVisible(true);findView.webContents.focus();findView.webContents.send('app:event',{type:'find-focus'});}
    else findView.setVisible(false);
  };
  const positionBookmark=()=>{
    if(win.isDestroyed())return;
    const [w]=win.getContentSize(),width=340,anchor=bookmarkAnchorRight||(w-220);
    const x=Math.max(8,Math.min(w-width-8,Math.round(anchor-width+18)));
    bookmarkView.setBounds({x,y:84,width,height:340});
  };
  const setBookmarkOpen=(open:boolean,anchorRight?:number)=>{
    if(typeof anchorRight==='number'&&Number.isFinite(anchorRight))bookmarkAnchorRight=anchorRight;
    bookmarkOpen=!!open;
    if(bookmarkOpen){win.contentView.addChildView(bookmarkView);positionBookmark();bookmarkView.setVisible(true);bookmarkView.webContents.focus();}
    else bookmarkView.setVisible(false);
  };
  const positionBrowserMenu=()=>{
    if(win.isDestroyed())return;
    const [w,h]=win.getContentSize(),width=268,height=Math.min(395,Math.max(260,h-96)),anchor=browserMenuAnchorRight||(w-14);
    const x=Math.max(8,Math.min(w-width-8,Math.round(anchor-width)));
    browserMenuView.setBounds({x,y:84,width,height});
  };
  const setBrowserMenuOpen=(open:boolean,anchorRight?:number)=>{
    if(typeof anchorRight==='number'&&Number.isFinite(anchorRight))browserMenuAnchorRight=anchorRight;
    browserMenuOpen=!!open;
    if(browserMenuOpen){win.contentView.addChildView(browserMenuView);positionBrowserMenu();browserMenuView.setVisible(true);browserMenuView.webContents.focus();}
    else browserMenuView.setVisible(false);
  };
  const positionOmnibox=()=>{
    if(win.isDestroyed())return;
    const [w]=win.getContentSize();
    const width=Math.max(260,Math.min(w-16,Math.round(omniboxBounds.width)));
    const x=Math.max(8,Math.min(w-width-8,Math.round(omniboxBounds.x)));
    const height=Math.max(60,Math.min(360,Math.round(omniboxBounds.height)));
    omniboxView.setBounds({x,y:Math.round(omniboxBounds.y),width,height});
  };
  const setOmniboxOpen=(open:boolean)=>{
    omniboxOpen=!!open;
    if(omniboxOpen){win.contentView.addChildView(omniboxView);positionOmnibox();omniboxView.setVisible(true);}
    else omniboxView.setVisible(false);
  };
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
    if(aiFloatWin&&!aiFloatWin.isDestroyed())aiFloatWin.webContents.send('app:event',event);
  };
  const emitWindow=()=>emit({type:'window-state',maximized:win.isMaximized()});
  win.on('maximize',emitWindow);win.on('unmaximize',emitWindow);win.on('restore',emitWindow);
  tabs=new Tabs(win,tabStore,()=>{tabs.layout();if(findOverlayOpen)positionFind();emit();},id=>{
    host?.forget(id);
    if(host?.active?.target.tabId===id){host.cancel(host.active.runId);void backend.request('chat.stop').catch(()=>{});}
  },error=>dialog.showErrorBox('Tab save failed',error.message),()=>{
    if(downloadsOpen)win.contentView.addChildView(downloadsView);
    if(omniboxOpen)win.contentView.addChildView(omniboxView);
    if(findOverlayOpen)win.contentView.addChildView(findView);
    if(bookmarkOpen)win.contentView.addChildView(bookmarkView);
    if(browserMenuOpen)win.contentView.addChildView(browserMenuView);
    if(imagePreviewOpen)win.contentView.addChildView(imagePreviewView);
  },()=>{if(downloadsOpen)setDownloadsOpen(false);if(omniboxOpen)setOmniboxOpen(false);if(bookmarkOpen)setBookmarkOpen(false);if(browserMenuOpen)setBrowserMenuOpen(false);},(url,title)=>{void repository.call('historyRecord',{url,title}).catch(()=>{});},event=>{
    if(event.type==='find-open'){setFindOverlayOpen(true);}
    else if(event.type==='find-result'&&!findView.webContents.isDestroyed()){findView.webContents.send('app:event',event);}
  });
  tabs.selectionChanged=()=>{void host?.clearImages();if(findOverlayOpen)setFindOverlayOpen(false);};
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
    const activeTab=tabs.items.find(t=>t.id===tabs.active);
    const settingsOpen=!!activeTab&&isInternalUrl(activeTab.url);
    return {...state,...(development?{development:true}:{}),window:{maximized:win.isMaximized()},tabs:tabs.state(),active:tabs.active,side:tabs.side,settingsOpen,findOpen:tabs.findOpen,bookmarked:!!activeTab?.url&&!settingsOpen&&bookmarkedUrls.has(activeTab.url),running,builtinTools,
      aiFloating:!!aiFloatWin&&!aiFloatWin.isDestroyed(),aiFloatPinned,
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
  const aiMethods=new Set(['model.save','model.remove','model.test','skill.toggle','skill.read','skill.remove','mcp.save','mcp.test','mcp.toggle','mcp.remove','tools.limit','execution.limits','chat.new','chat.remove','chat.removeMany','chat.compact','chat.pin','chat.list','chat.get','chat.select','run.list','run.get']);
  const downloadMethods=new Set(['state','download.cancel','download.open','download.reveal','download.clear','downloads.toggle','downloads.resize']);
  const omniboxMethods=new Set(['omnibox.pick','omnibox.preview','omnibox.close']);
  const findMethods=new Set(['find.query','find.open']);
  const bookmarkMethods=new Set(['bookmark.save','bookmark.toggle','bookmark.remove','bookmark.folder.create','bookmark.popover']);
  const menuMethods=new Set(['browser.menu','tab.new','tab.zoom','devtools.toggle','find.open','downloads.toggle','settings']);
  ipcMain.handle('app:invoke',async(event,method:string,args:any={})=>{
    if(quitting)return;
    const isMain=event.sender===win.webContents&&event.senderFrame===win.webContents.mainFrame;
    const isAiFloat=!!aiFloatWin&&!aiFloatWin.isDestroyed()&&event.sender===aiFloatWin.webContents&&event.senderFrame===aiFloatWin.webContents.mainFrame;
    const isDownloads=event.sender===downloadsView.webContents&&event.senderFrame===downloadsView.webContents.mainFrame;
    const isOmnibox=event.sender===omniboxView.webContents&&event.senderFrame===omniboxView.webContents.mainFrame;
    const isFind=event.sender===findView.webContents&&event.senderFrame===findView.webContents.mainFrame;
    const isBookmark=event.sender===bookmarkView.webContents&&event.senderFrame===bookmarkView.webContents.mainFrame;
    const isBrowserMenu=event.sender===browserMenuView.webContents&&event.senderFrame===browserMenuView.webContents.mainFrame;
    const isImagePreview=event.sender===imagePreviewView.webContents&&event.senderFrame===imagePreviewView.webContents.mainFrame;
    if(!isMain&&!isAiFloat&&!(isDownloads&&downloadMethods.has(method))&&!(isOmnibox&&omniboxMethods.has(method))&&!(isFind&&findMethods.has(method))&&!(isBookmark&&bookmarkMethods.has(method))&&!(isBrowserMenu&&menuMethods.has(method))&&!(isImagePreview&&method==='image.preview.close'))throw new Error('Untrusted caller');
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
          {label:'重新加载',enabled:!!tab.url&&!isInternalUrl(tab.url),click:()=>tabs.reload(id)},
          {label:'复制标签页',click:()=>tabs.duplicate(id)},
          {type:'separator'},
          {label:'关闭标签页',click:()=>tabs.close(id)},
          {label:'关闭其他标签页',enabled:tabs.items.length>1,click:()=>tabs.closeOthers(id)},
          {label:'关闭右侧标签页',enabled:index>=0&&index<tabs.items.length-1,click:()=>tabs.closeRight(id)}
        ]).popup({window:win});
        return;
      }
      case 'navigate':setOmniboxOpen(false);if(typeof args.url!=='string')throw new Error('无效网址');return tabs.navigate(tabs.active,args.url);
      case 'navigation':return tabs.action(String(args.action));
      case 'find.open':setFindOverlayOpen(!!args.open);return findOverlayOpen;
      case 'find.query':return tabs.find(String(args.text??''),args.forward!==false,!!args.findNext);
      case 'tab.zoom':{
        const mode=args.mode==='in'||args.mode==='out'?args.mode:'reset';
        const factor=tabs.zoom(mode);
        const active=tabs.items.find(t=>t.id===tabs.active);
        const hasPage=!!active?.url&&!isInternalUrl(active.url);
        if(browserMenuOpen&&!browserMenuView.webContents.isDestroyed())browserMenuView.webContents.send('app:event',{type:'menu-data',zoom:Math.round(factor*100),hasPage});
        return factor;
      }
      case 'devtools.toggle':setBrowserMenuOpen(false);tabs.toggleDevTools();return;
      case 'history.list':return repository.call('historyList',args);
      case 'history.remove':return repository.call('historyRemove',args);
      case 'history.clear':return repository.call('historyClear',{});
      case 'bookmark.list':return repository.call('bookmarkList',args);
      case 'bookmark.save':{const res=await repository.call('bookmarkSave',args);await syncBookmarkedUrls();emit();return res;}
      case 'bookmark.toggle':{const res=await repository.call('bookmarkToggle',args);await syncBookmarkedUrls();emit();return res;}
      case 'bookmark.remove':{const res=await repository.call('bookmarkRemove',args);await syncBookmarkedUrls();emit();return res;}
      case 'bookmark.move':{const res=await repository.call('bookmarkMove',args);emit();return res;}
      case 'bookmark.folder.create':{const res=await repository.call('bookmarkFolderCreate',args);emit();return res;}
      case 'bookmark.folder.rename':{const res=await repository.call('bookmarkFolderRename',args);emit();return res;}
      case 'bookmark.folder.remove':{const res=await repository.call('bookmarkFolderRemove',args);await syncBookmarkedUrls();emit();return res;}
      case 'bookmark.popover':{
        if(!args.open){setBookmarkOpen(false);return false;}
        const active=tabs.items.find(t=>t.id===tabs.active);
        if(!active?.url||isInternalUrl(active.url))return false;
        setDownloadsOpen(false);setOmniboxOpen(false);setBrowserMenuOpen(false);
        const already=bookmarkedUrls.has(active.url);
        if(!already){await repository.call('bookmarkSave',{url:active.url,title:active.title,folderId:'bar'});await syncBookmarkedUrls();emit();}
        const [saved,list]=await Promise.all([repository.call('bookmarkGet',{url:active.url}),repository.call('bookmarkList',{})]);
        if(!bookmarkView.webContents.isDestroyed())bookmarkView.webContents.send('app:event',{type:'bookmark-data',url:active.url,title:saved?.title??active.title,folderId:saved?.folderId??'bar',folders:list?.folders??[],isNew:!already});
        setBookmarkOpen(true,args.anchorRight);
        return true;
      }
      case 'browser.menu':{
        if(!args.open){setBrowserMenuOpen(false);return false;}
        setDownloadsOpen(false);setOmniboxOpen(false);setBookmarkOpen(false);
        const active=tabs.items.find(t=>t.id===tabs.active);
        const hasPage=!!active?.url&&!isInternalUrl(active.url);
        const zoom=hasPage&&!active.view.webContents.isDestroyed()?Math.round((active.view.webContents.getZoomFactor?.()??1)*100):100;
        if(!browserMenuView.webContents.isDestroyed())browserMenuView.webContents.send('app:event',{type:'menu-data',zoom,hasPage});
        setBrowserMenuOpen(true,args.anchorRight);
        return true;
      }
      case 'omnibox.open':{
        if(!args.open){setOmniboxOpen(false);return;}
        const query=typeof args.query==='string'?args.query:'';
        if(Number.isFinite(args.x)&&Number.isFinite(args.y)&&Number.isFinite(args.width)){
          omniboxBounds={x:Number(args.x),y:Number(args.y),width:Number(args.width),height:Number(args.height)||320};
        }
        const q=query.trim().toLowerCase();
        const openTabs=tabs.state().filter(t=>t.url&&(!q||t.title.toLowerCase().includes(q)||t.url.toLowerCase().includes(q))).slice(0,4);
        const res=await repository.call('omniboxSuggest',{query});
        const total=openTabs.length+(res.bookmarks?.length??0)+(res.history?.length??0);
        if(!total){setOmniboxOpen(false);return;}
        omniboxBounds.height=Math.min(340,total*44+16);
        if(!omniboxView.webContents.isDestroyed())omniboxView.webContents.send('app:event',{type:'omnibox-data',query,tabs:openTabs,bookmarks:res.bookmarks??[],history:res.history??[]});
        setOmniboxOpen(true);return;
      }
      case 'omnibox.nav':if(omniboxOpen&&!omniboxView.webContents.isDestroyed())omniboxView.webContents.send('app:event',{type:'omnibox-nav',key:String(args.key??'')});return;
      case 'omnibox.preview':if(typeof args.url==='string'&&!win.isDestroyed())win.webContents.send('app:event',{type:'omnibox-preview',url:args.url});return;
      case 'omnibox.close':setOmniboxOpen(false);return;
      case 'omnibox.pick':{
        setOmniboxOpen(false);
        if(typeof args.tabId==='string'&&tabs.items.some(t=>t.id===args.tabId))tabs.select(args.tabId);
        else if(typeof args.url==='string')await tabs.navigate(tabs.active,args.url);
        return;
      }
      case 'navigation.menu':{
        const active=tabs.items.find(t=>t.id===tabs.active);
        const canReload=!!active?.url&&!isInternalUrl(active.url);
        Menu.buildFromTemplate([
          {label:'正常加载',enabled:canReload,click:()=>{if(active)tabs.reload(active.id);}},
          {label:'清除缓存加载',enabled:canReload,click:()=>{if(active)void tabs.reloadClearCache(active.id);}}
        ]).popup({window:win});
        return;
      }
      case 'side':tabs.side=!!args.open;tabs.layout();emit();return;
      case 'ai.float':{
        if(args.open){
          tabs.side=false;tabs.layout();
          if(!aiFloatWin||aiFloatWin.isDestroyed()){
            aiFloatWin=new BrowserWindow({width:420,height:680,minWidth:340,minHeight:460,frame:false,alwaysOnTop:aiFloatPinned,backgroundColor:'#fcfdfd',webPreferences:{preload:path.join(__dirname,'panel-preload.js'),contextIsolation:true,nodeIntegration:false,sandbox:true}});
            aiFloatWin.webContents.setWindowOpenHandler(()=>({action:'deny'}));
            aiFloatWin.webContents.on('will-navigate',e=>e.preventDefault());
            aiFloatWin.on('closed',()=>{aiFloatWin=undefined;emit();});
            await aiFloatWin.loadFile(path.join(__dirname,'../ui/index.html'),{query:{mode:'ai-float'}});
            void aiFloatWin.webContents.setVisualZoomLevelLimits(1,1).catch(()=>{});
          }else{
            aiFloatWin.setAlwaysOnTop(aiFloatPinned);
            aiFloatWin.show();aiFloatWin.focus();
          }
        }else{
          if(aiFloatWin&&!aiFloatWin.isDestroyed())aiFloatWin.close();
          if(args.dock){tabs.side=true;tabs.layout();if(!win.isDestroyed()){if(win.isMinimized())win.restore();win.show();win.focus();}}
        }
        emit();return;
      }
      case 'ai.float.pin':{
        aiFloatPinned=!!args.pinned;
        if(aiFloatWin&&!aiFloatWin.isDestroyed())aiFloatWin.setAlwaysOnTop(aiFloatPinned);
        emit();return aiFloatPinned;
      }
      case 'settings':{
        setBrowserMenuOpen(false);setBookmarkOpen(false);setFindOverlayOpen(false);
        if(args.open){
          const sec=typeof args.section==='string'?args.section:'';
          const target=sec==='history'?'dv://history':sec==='bookmarks'?'dv://bookmarks':sec?`dv://settings/${sec}`:'dv://settings';
          tabs.openInternal(target);
          if(!win.isDestroyed()){if(win.isMinimized())win.restore();win.show();win.focus();}
        }else{
          const active=tabs.items.find(t=>t.id===tabs.active);
          if(active&&isInternalUrl(active.url))tabs.close(active.id);
        }
        return;
      }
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
  win.webContents.on('before-input-event',(event,input)=>{if(tabs.shortcut(input))event.preventDefault();});win.on('resize',()=>{tabs.layout();if(downloadsOpen)positionDownloads();if(findOverlayOpen)positionFind();if(bookmarkOpen)positionBookmark();if(browserMenuOpen)positionBrowserMenu();if(imagePreviewOpen)positionImagePreview();});
  win.on('blur',()=>{if(downloadsOpen)setDownloadsOpen(false);if(omniboxOpen)setOmniboxOpen(false);});
  win.on('closed',()=>{host.reset();tabs.destroy();if(aiFloatWin&&!aiFloatWin.isDestroyed())aiFloatWin.close();for(const v of [downloadsView,omniboxView,findView,bookmarkView,browserMenuView,imagePreviewView])if(!v.webContents.isDestroyed())v.webContents.close();});
  const restored={urls:[...tabStore.tabs.urls],active:tabStore.tabs.active};
  for(const url of restored.urls.length?restored.urls:[''])tabs.create(/^https?:/.test(url)||isInternalUrl(url)?url:'');
  if(tabs.items[restored.active])tabs.select(tabs.items[restored.active].id);
  if(development)dev=await attachDevelopment({win,tabs,overlays:[downloadsView,omniboxView,findView,bookmarkView,browserMenuView,imagePreviewView],busy:()=>service.busy||!!host.active||!!backend.state.running,
    restartBackend:async()=>{await service.stop();await service.start();emit();}});
  await win.loadFile(path.join(__dirname,'../ui/index.html'));
  await downloadsView.webContents.loadFile(path.join(__dirname,'../ui/downloads.html'));
  await omniboxView.webContents.loadFile(path.join(__dirname,'../ui/omnibox.html'));
  await findView.webContents.loadFile(path.join(__dirname,'../ui/find.html'));
  await bookmarkView.webContents.loadFile(path.join(__dirname,'../ui/bookmark.html'));
  await browserMenuView.webContents.loadFile(path.join(__dirname,'../ui/browser-menu.html'));
  await imagePreviewView.webContents.loadFile(path.join(__dirname,'../ui/image-preview.html'));
  for(const wc of [win.webContents,downloadsView.webContents,omniboxView.webContents,findView.webContents,bookmarkView.webContents,browserMenuView.webContents,imagePreviewView.webContents]){
    void wc.setVisualZoomLevelLimits(1,1).catch(()=>{});
  }
  void service.start().catch(()=>{}).finally(()=>dev?.ready());
}).catch(error=>{dialog.showErrorBox('DV-AGENT 启动失败',String(error.message));app.exit(1);});
app.on('before-quit',event=>{if(!quitting&&backend){event.preventDefault();quitting=true;host.reset();void (async()=>{await service.stop();await tabStore.save();await repository.close();})().catch(error=>dialog.showErrorBox('Data save failed',error.message)).finally(()=>app.quit());}});
app.on('window-all-closed',()=>app.quit());
