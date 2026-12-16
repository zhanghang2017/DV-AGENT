import {HistoryConfirmation} from './history-confirmation.js';
import {app,BrowserWindow,Menu,WebContentsView,ipcMain,session,dialog,safeStorage,shell,clipboard,protocol,net} from 'electron';
import {ChatImages} from './chat-images.js';
import {ToolResults} from './tool-results.js';
import {ArtifactsStore} from './artifacts.js';
import {PREVIEW_MAX_BYTES,readBoundedUtf8,renderCsvPreviewHTML,renderMarkdownPreviewHTML} from './artifact-preview.js';
import {pathToFileURL} from 'node:url';
import {decodeChatImage} from './image-codec.js';
import path from 'node:path';
import {mkdirSync,existsSync,readFileSync,constants as fsConstants} from 'node:fs';
import {access,copyFile,mkdir,rm} from 'node:fs/promises';
import {Repository} from './repository.js';
import {DesktopApplication} from './application.js';
import {Tabs,isInternalUrl,address,buildOmniboxDirectSuggestion,buildTabContext,clampSideWidth,SASH_WIDTH,MIN_SIDE_WIDTH,MAX_SIDE_WIDTH,MIN_WORKSPACE_WIDTH} from './tabs.js';
import {CertificatePolicy} from './certificate-policy.js';
import {rankOmniboxSuggestions} from './omnibox-ranker.js';
import {createIncognitoWindow} from './incognito-window.js';
import {PasswordManager} from './password-manager.js';
import {searchURL,configureSearchEngine,currentSearchEngine} from './search-url.js';
import {TabStore} from './tab-store.js';
import {BackendBridge} from './backend.js';
import {DesktopHost} from './host.js';
import {createWorkspaceSandbox,takeModalCredentials} from './workspace-exec.js';
import {browserTools} from './browser-tools.js';
import {dataDirectory} from './profile.js';
import {attachDevelopment} from './development.js';
import {DownloadManager} from './downloads.js';
import {FILESYSTEM_ID,filesystemDirectory,filesystemRuntime,initializeFilesystem} from './filesystem.js';
import {initializePackageServices,packageRuntime} from './builtin-packages.js';

const root=app.isPackaged?app.getAppPath():path.resolve(__dirname,'../..');
const envPath=path.join(app.isPackaged?path.dirname(app.getPath('exe')):root,'.env');
const modalEnv=new Map<string,string>();
if(existsSync(envPath)){
  for(const raw of readFileSync(envPath,'utf8').split(/\r?\n/)){
    const line=raw.trim();if(!line||line.startsWith('#'))continue;
    const eq=line.indexOf('=');if(eq<=0)continue;
    const key=line.slice(0,eq).trim();let val=line.slice(eq+1).trim();
    if((val.startsWith('"')&&val.endsWith('"'))||(val.startsWith("'")&&val.endsWith("'")))val=val.slice(1,-1);
    if(/^MODAL_TOKEN_(?:ID|SECRET)$/i.test(key)){
      if(!modalEnv.has(key.toUpperCase()))modalEnv.set(key.toUpperCase(),val);
      continue;
    }
    if(key&&!(key in process.env))process.env[key]=val;
  }
}
const modalCredentials=takeModalCredentials(process.env,modalEnv);
modalEnv.clear();
const development=!app.isPackaged&&process.env.DV_AGENT_DEV==='1'&&!!process.send;
let dev:Awaited<ReturnType<typeof attachDevelopment>>|undefined;
const profile=process.env.DV_AGENT_DATA_DIR?path.resolve(process.env.DV_AGENT_DATA_DIR):dataDirectory(root,app.getPath('exe'),app.isPackaged);
mkdirSync(profile,{recursive:true});
app.setPath('userData',profile);app.setPath('sessionData',profile);
app.setAppLogsPath(path.join(profile,'logs'));app.setPath('crashDumps',path.join(profile,'crashes'));
protocol.registerSchemesAsPrivileged([{scheme:'artifact',privileges:{standard:true,secure:true,supportFetchAPI:true,corsEnabled:true}}]);

let win:BrowserWindow;let tabs:Tabs;let tabStore:TabStore;let backend:BackendBridge;let host:DesktopHost;let service:DesktopApplication;let repository:Repository;let quitting=false;
const certificatePolicy=new CertificatePolicy();
app.on('certificate-error',(event,webContents,url,error,certificate,callback)=>{
  const decision=certificatePolicy.handleCertificateError(webContents,url,error,certificate);
  if(decision.allow){
    event.preventDefault();
    callback(true);
    return;
  }
  callback(false);
});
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
  const artifacts=new ArtifactsStore(path.join(profile,'artifacts'));
  const passwords=new PasswordManager(repository);
  const configuredPartitions=new Set<string>();
  const ensurePartition=(partitionName:string)=>{
    if(!partitionName||configuredPartitions.has(partitionName))return;
    configuredPartitions.add(partitionName);
    const sess=session.fromPartition(partitionName);
    sess.setPermissionRequestHandler((_wc,_permission,callback)=>callback(false));
    sess.protocol.handle('artifact',async request=>{
      try{
        const reqUrl=new URL(request.url);
        const {filePath,mimeType}=await artifacts.resolvePreviewUrl(request.url);
        const ext=path.extname(filePath).toLowerCase();
        if(reqUrl.searchParams.get('preview')==='1'&&(ext==='.csv'||ext==='.tsv'||ext==='.md')){
          const {text:raw,truncated}=await readBoundedUtf8(filePath,PREVIEW_MAX_BYTES);
          const html=ext==='.md'?renderMarkdownPreviewHTML(path.basename(filePath),raw,truncated):renderCsvPreviewHTML(path.basename(filePath),raw,ext==='.tsv'?'\t':',',{truncatedByBytes:truncated});
          return new Response(html,{status:200,headers:{'content-type':'text/html; charset=utf-8'}});
        }
        const res=await net.fetch(pathToFileURL(filePath).href);
        const headers=new Headers(res.headers);
        headers.set('content-type',mimeType);
        return new Response(res.body,{status:res.status,headers});
      }catch(error:any){
        return new Response(String(error?.message||'Artifact not found'),{status:404,headers:{'content-type':'text/plain; charset=utf-8'}});
      }
    });
    if(downloads)downloads.attach(sess);
  };
  let profiles:any[]=await repository.call('profileList').catch(()=>[]);
  let currentProfile:any=await repository.call('activeProfile').catch(()=>null);
  if(!currentProfile&&profiles.length){currentProfile=await repository.call('profileSelect',{id:profiles[0].id}).catch(()=>profiles[0]);}
  let needsProfileOnboarding=profiles.length===0;
  const activePartition=()=>currentProfile?.partitionName||'persist:browser';
  const prefs=await repository.call('browserPrefs').catch(()=>({searchEngine:'bing',customSearchUrl:'',passwordSavePrompt:true,passwordAutoFill:true,downloadDir:'',downloadAskSave:false}));
  configureSearchEngine(prefs?.searchEngine||'bing',prefs?.customSearchUrl||'');
  const autofillAndDownloadPrefs={
    passwordSavePrompt:prefs?.passwordSavePrompt!==false,
    passwordAutoFill:prefs?.passwordAutoFill!==false,
    downloadDir:typeof prefs?.downloadDir==='string'?prefs.downloadDir:'',
    downloadAskSave:!!prefs?.downloadAskSave
  };
  const activeDownloadDir=()=>autofillAndDownloadPrefs.downloadDir||app.getPath('downloads');
  await initializeFilesystem(repository);
  await initializePackageServices(repository);
  repository.onFailure=error=>{host?.reset();void backend?.stop().catch(()=>{});dialog.showErrorBox("Storage unavailable",error.message);};
  tabStore=new TabStore(repository);
  if(!needsProfileOnboarding&&currentProfile){await tabStore.load(currentProfile.id);}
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
  const contextMenuView=createOverlay();
  const imagePreviewView=createOverlay();
  const dragShieldView=createOverlay();
  const passwordPromptView=createOverlay();
  const historyConfirmation=new HistoryConfirmation(win,path.join(__dirname,'panel-preload.js'),path.join(__dirname,'../ui/history-confirmation.html'));
  let downloadsOpen=false,downloadsAnchorRight=0,downloadsHeight=140,imagePreviewOpen=false,omniboxOpen=false,omniboxHold=false,lastOmniboxQuery='',sideDragActive=false;
  let findOverlayOpen=false,bookmarkOpen=false,bookmarkAnchorRight=0,browserMenuOpen=false,browserMenuRightInset=18,passwordPromptOpen=false;
  let contextMenuOpen=false;
  let contextMenuState:{tabId:string;x:number;y:number;linkHref:string;srcURL:string;selected:string}|null=null;
  let omniboxBounds={x:120,y:84,width:520,height:320};
  let aiFloatWin:BrowserWindow|undefined,aiFloatPinned=true,aiFloatBounds={width:480,height:720};
  const bookmarkedUrls=new Set<string>();
  const syncBookmarkedUrls=async()=>{
    if(!currentProfile){bookmarkedUrls.clear();return;}
    const res=await repository.call('bookmarkList',{profileId:currentProfile.id}).catch(()=>({items:[]}));
    bookmarkedUrls.clear();
    for(const item of res?.items??[])if(typeof item.url==='string')bookmarkedUrls.add(item.url);
  };
  await syncBookmarkedUrls();
  const positionFind=()=>{
    if(win.isDestroyed())return;
    const [w]=win.getContentSize(),sideW=tabs?.side?tabs.effectiveSideWidth(w)+SASH_WIDTH:0,width=360;
    const x=Math.max(8,w-sideW-width-16);
    findView.setBounds({x,y:94,width,height:58});
  };
  const setFindOverlayOpen=(open:boolean)=>{
    if(open&&historyConfirmation.open)return;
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
    if(open&&historyConfirmation.open)return;
    if(typeof anchorRight==='number'&&Number.isFinite(anchorRight))bookmarkAnchorRight=anchorRight;
    bookmarkOpen=!!open;
    if(bookmarkOpen){win.contentView.addChildView(bookmarkView);positionBookmark();bookmarkView.setVisible(true);bookmarkView.webContents.focus();}
    else bookmarkView.setVisible(false);
  };
  const positionPasswordPrompt=()=>{
    if(win.isDestroyed())return;
    const [w,h]=win.getContentSize();
    // Leave room for the shadow padding of .password-prompt-page.
    const width=Math.min(w,368),y=72;
    passwordPromptView.setBounds({x:w-width,y,width,height:Math.min(h-y,270)});
  };
  const setPasswordPromptOpen=(open:boolean)=>{
    if(open&&historyConfirmation.open)return;
    passwordPromptOpen=!!open;
    if(passwordPromptOpen){setDownloadsOpen(false);setOmniboxOpen(false);setBookmarkOpen(false);setBrowserMenuOpen(false);win.contentView.addChildView(passwordPromptView);positionPasswordPrompt();passwordPromptView.setVisible(true);}
    else passwordPromptView.setVisible(false);
  };
  const positionBrowserMenu=()=>{
    if(win.isDestroyed())return;
    const [w,h]=win.getContentSize(),top=88;
    // Match the transparent padding of .browser-menu-page around the menu.
    const shadow={inline:20,top:16,bottom:24};
    const width=Math.min(260,w-shadow.inline*2);
    const height=Math.min(410,h-top-shadow.bottom);
    const rightInset=Math.max(shadow.inline,browserMenuRightInset);
    const left=Math.max(shadow.inline,w-width-rightInset);
    browserMenuView.setBounds({
      x:left-shadow.inline,y:top-shadow.top,
      width:width+shadow.inline*2,height:height+shadow.top+shadow.bottom
    });
  };
  const setBrowserMenuOpen=(open:boolean,anchorRight?:number)=>{
    if(open&&historyConfirmation.open)return;
    if(typeof anchorRight==='number'&&Number.isFinite(anchorRight)){
      browserMenuRightInset=win.getContentSize()[0]-Math.round(anchorRight)+4;
    }
    browserMenuOpen=!!open;
    if(browserMenuOpen){win.contentView.addChildView(browserMenuView);positionBrowserMenu();browserMenuView.setVisible(true);browserMenuView.webContents.focus();}
    else browserMenuView.setVisible(false);
  };
  const setContextMenuOpen=(open:boolean)=>{
    if(open&&historyConfirmation.open)return;
    contextMenuOpen=!!open;
    if(!contextMenuOpen){contextMenuState=null;contextMenuView.setVisible(false);}
  };
  const openContextMenu=(tabId:string,params:Electron.ContextMenuParams)=>{
    if(historyConfirmation.open)return;
    if(win.isDestroyed()||contextMenuView.webContents.isDestroyed())return;
    const tab=tabs.items.find(t=>t.id===tabId);
    if(!tab||tab.view.webContents.isDestroyed())return;
    const wc=tab.view.webContents;
    let linkHref='';
    try{if(params.linkURL)linkHref=address(params.linkURL);}catch{}
    const selected=(params.selectionText??'').trim();
    const items:Array<{type?:string;id?:string;label?:string;icon?:string;shortcut?:string;enabled?:boolean;accent?:boolean}>=[];
    if(linkHref){
      items.push({id:'open-link-tab',label:'在新标签页中打开链接',icon:'external'});
      items.push({id:'copy-link',label:'复制链接地址',icon:'link'});
      items.push({type:'separator'});
    }
    if(params.mediaType==='image'&&params.srcURL){
      items.push({id:'copy-image',label:'复制图片',icon:'image'});
      items.push({id:'copy-image-url',label:'复制图片地址',icon:'link'});
      items.push({type:'separator'});
    }
    if(selected){
      items.push({id:'copy',label:'复制',icon:'copy',shortcut:'Ctrl+C'});
      items.push({id:'search-selection',label:`搜索“${selected.slice(0,14)}${selected.length>14?'…':''}”`,icon:'search'});
      items.push({id:'ask-ai',label:'问问 AI 助手',icon:'sparkle',accent:true});
      items.push({type:'separator'});
    }
    if(params.isEditable){
      items.push({id:'cut',label:'剪切',icon:'cut',shortcut:'Ctrl+X',enabled:params.editFlags.canCut});
      items.push({id:'copy',label:'复制',icon:'copy',shortcut:'Ctrl+C',enabled:params.editFlags.canCopy});
      items.push({id:'paste',label:'粘贴',icon:'paste',shortcut:'Ctrl+V',enabled:params.editFlags.canPaste});
      items.push({type:'separator'});
    }
    items.push({id:'back',label:'后退',icon:'back',shortcut:'Alt+←',enabled:wc.navigationHistory.canGoBack()});
    items.push({id:'forward',label:'前进',icon:'forward',shortcut:'Alt+→',enabled:wc.navigationHistory.canGoForward()});
    items.push({id:'reload',label:'重新加载',icon:'reload',shortcut:'Ctrl+R',enabled:!!tab.url});
    items.push({type:'separator'});
    if(!selected){
      items.push({id:'ask-ai',label:'问问 AI 助手',icon:'sparkle',accent:true});
      items.push({type:'separator'});
    }
    items.push({id:'inspect',label:'检查元素',icon:'code',shortcut:'F12'});
    const itemCount=items.filter(i=>i.type!=='separator').length;
    const sepCount=items.length-itemCount;
    const width=264;
    const height=itemCount*33+sepCount*9+22;
    const [w,h]=win.getContentSize();
    const sideW=tabs.side?tabs.effectiveSideWidth(w)+SASH_WIDTH:0;
    const maxW=Math.max(width+8,w-sideW);
    let x=Math.round(params.x);
    let y=Math.round(params.y+88);
    if(x+width>maxW-4)x=Math.max(4,x-width);
    if(y+height>h-4)y=Math.max(4,y-height);
    x=Math.max(4,Math.min(maxW-width-4,x));
    y=Math.max(4,Math.min(h-height-4,y));
    contextMenuState={tabId,x:params.x,y:params.y,linkHref,srcURL:params.srcURL||'',selected};
    setDownloadsOpen(false);setOmniboxOpen(false);setBookmarkOpen(false);setBrowserMenuOpen(false);
    contextMenuView.webContents.send('app:event',{type:'context-menu-data',items});
    win.contentView.addChildView(contextMenuView);
    contextMenuView.setBounds({x,y,width,height});
    contextMenuOpen=true;
    contextMenuView.setVisible(true);
    contextMenuView.webContents.focus();
  };
  const positionOmnibox=()=>{
    if(win.isDestroyed())return;
    const [w]=win.getContentSize();
    const width=Math.max(300,Math.min(w,Math.round(omniboxBounds.width)));
    const x=Math.max(0,Math.min(w-width,Math.round(omniboxBounds.x)));
    const height=Math.max(76,Math.min(390,Math.round(omniboxBounds.height)));
    omniboxView.setBounds({x,y:Math.round(omniboxBounds.y),width,height});
  };
  const refreshOmnibox=async(query:string)=>{
    lastOmniboxQuery=query;
    const direct=buildOmniboxDirectSuggestion(query);
    const res=!currentProfile?{searchHistory:[],bookmarks:[],history:[]}:await repository.call('omniboxSuggest',{profileId:currentProfile.id,query});
    const items=rankOmniboxSuggestions({query,direct,openTabs:tabs.state(),searchHistory:res.searchHistory??[],bookmarks:res.bookmarks??[],history:res.history??[],maxItems:8});
    if(!items.length){setOmniboxOpen(false);return;}
    omniboxBounds.height=Math.min(380,items.length*40+44);
    if(!omniboxView.webContents.isDestroyed())omniboxView.webContents.send('app:event',{type:'omnibox-data',query,items});
    setOmniboxOpen(true);
  };
  const setOmniboxOpen=(open:boolean)=>{
    if(open&&historyConfirmation.open)return;
    omniboxOpen=!!open;
    if(omniboxOpen){win.contentView.addChildView(omniboxView);positionOmnibox();omniboxView.setVisible(true);}
    else{omniboxHold=false;omniboxView.setVisible(false);}
  };
  const positionImagePreview=()=>{
    if(win.isDestroyed())return;
    const [w,h]=win.getContentSize();
    imagePreviewView.setBounds({x:0,y:0,width:w,height:h});
  };
  const positionDragShield=()=>{
    if(win.isDestroyed())return;
    const [w,h]=win.getContentSize();
    dragShieldView.setBounds({x:0,y:88,width:w,height:Math.max(0,h-88)});
  };
  const stopSideDrag=(commitWidth?:number,save=true)=>{
    if(!sideDragActive)return;
    sideDragActive=false;
    dragShieldView.setVisible(false);
    if(!dragShieldView.webContents.isDestroyed())dragShieldView.webContents.send('app:event',{type:'side-drag-stop'});
    if(typeof commitWidth==='number'&&Number.isFinite(commitWidth)&&!win.isDestroyed()){
      const [w]=win.getContentSize();
      tabs.sideWidth=clampSideWidth(commitWidth,w);
      tabs.layout();
      if(findOverlayOpen)positionFind();
    }
    if(!win.webContents.isDestroyed())win.webContents.send('app:event',{type:'side-resize-end',width:tabs.effectiveSideWidth()||tabs.sideWidth,save});
  };
  const setImagePreviewOpen=(open:boolean)=>{
    if(open&&historyConfirmation.open)return;
    imagePreviewOpen=!!open;
    if(imagePreviewOpen){win.contentView.addChildView(imagePreviewView);positionImagePreview();imagePreviewView.setVisible(true);imagePreviewView.webContents.focus();}
    else{imagePreviewView.setVisible(false);if(!imagePreviewView.webContents.isDestroyed())imagePreviewView.webContents.send('app:event',{type:'image-preview-clear'});}
  };
  const positionDownloads=()=>{
    if(win.isDestroyed())return;
    const [w]=win.getContentSize(),width=348,height=Math.min(410,Math.max(96,downloadsHeight+24));
    const anchor=downloadsAnchorRight||(w-150);
    const x=Math.max(8,Math.min(w-width-8,Math.round(anchor-width+14)));
    downloadsView.setBounds({x,y:84,width,height});
  };
  const setDownloadsOpen=(open:boolean,anchorRight?:number)=>{
    if(open&&historyConfirmation.open)return;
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
  let profileChanging=false;
  async function changeProfile<T>(change:()=>Promise<T>):Promise<T>{
    if(profileChanging)throw new Error('正在切换身份，请稍后重试');
    if(service.busy)throw new Error('请先停止正在执行的 AI 任务');
    profileChanging=true;
    historyConfirmation.cancel();
    if(aiFloatWin&&!aiFloatWin.isDestroyed())aiFloatWin.webContents.send('app:event',{type:'history-confirmation-cancel'});
    try{return await change();}
    finally{profileChanging=false;}
  }
  const incognitoHandlers=new Map<Electron.WebContents,(method:string,args:any,frame:Electron.WebFrameMain|null)=>Promise<any>>();
  const openIncognitoWindow=()=>{void createIncognitoWindow({repository,uiRoot:path.join(__dirname,'../ui'),preloadPath:path.join(__dirname,'panel-preload.js'),onNewIncognito:openIncognitoWindow,registerHandler:(wc,h)=>incognitoHandlers.set(wc,h),unregisterHandler:wc=>incognitoHandlers.delete(wc),certificatePolicy}).catch(()=>{});};
  tabs=new Tabs(win,tabStore,()=>{tabs.layout();historyConfirmation.keepFocus();if(findOverlayOpen)positionFind();emit();},id=>{
    passwords.clearPending(id);
    host?.forget(id);
    const run=host?.activeRuns.find(a=>a.target.tabId===id);
    if(run){host.cancel(run.runId);void backend.request('chat.stop',{runId:run.runId}).catch(()=>{});}
  },error=>dialog.showErrorBox('Tab save failed',error.message),()=>{
    if(downloadsOpen)win.contentView.addChildView(downloadsView);
    if(omniboxOpen)win.contentView.addChildView(omniboxView);
    if(findOverlayOpen)win.contentView.addChildView(findView);
    if(bookmarkOpen)win.contentView.addChildView(bookmarkView);
    if(browserMenuOpen)win.contentView.addChildView(browserMenuView);
    if(contextMenuOpen)win.contentView.addChildView(contextMenuView);
    if(imagePreviewOpen)win.contentView.addChildView(imagePreviewView);
    if(passwordPromptOpen)win.contentView.addChildView(passwordPromptView);
    historyConfirmation.raise();
  },()=>{if(downloadsOpen)setDownloadsOpen(false);if(omniboxOpen)setOmniboxOpen(false);if(bookmarkOpen)setBookmarkOpen(false);if(browserMenuOpen)setBrowserMenuOpen(false);if(contextMenuOpen)setContextMenuOpen(false);},(url,title,tabId)=>{
    if(currentProfile)void repository.call('historyRecord',{profileId:currentProfile.id,url,title}).catch(()=>{});
    if(tabId&&currentProfile){
      const pending=passwords.peekPending(tabId);
      if(pending&&pending.profileId===currentProfile.id&&url&&url!==pending.submittedUrl){
        passwords.takePending(tabId);
        void (async()=>{
          const {items}=await passwords.candidates(currentProfile.id,pending.origin);
          const isUpdate=items.some((i:any)=>i.username===pending.username);
          if(!passwordPromptView.webContents.isDestroyed())passwordPromptView.webContents.send('app:event',{type:'password-prompt-data',origin:pending.origin,username:pending.username,password:pending.password,isUpdate});
          setPasswordPromptOpen(true);
        })().catch(()=>{});
      }
    }
  },event=>{
    if(event.type==='find-open'){setFindOverlayOpen(true);}
    else if(event.type==='find-result'&&!findView.webContents.isDestroyed()){findView.webContents.send('app:event',event);}
  },openContextMenu,()=>{const p=activePartition();ensurePartition(p);return p;},query=>{if(currentProfile)void repository.call('searchHistoryRecord',{profileId:currentProfile.id,query,engineId:currentSearchEngine().engine}).catch(()=>{});},openIncognitoWindow,certificatePolicy);
  host=new DesktopHost(tabs,()=>emit(),(runId,waiting)=>{if(backend?.status==='ready')void backend.request('run.permission',{runId,waiting}).catch(()=>{});},
    id=>!!repository.publicSettings().mcp.some((config:any)=>config.id===id&&config.enabled),{
      directory:()=>activeDownloadDir(),save:(url,filename,signal)=>downloads.savePng(url,filename,signal)
    },undefined,()=>repository.publicSettings().approvalMode==='full_access',path.join(profile,'screenshots'),images,toolResults,artifacts,
    createWorkspaceSandbox(process.env.DV_AGENT_SMOKE==='1'&&process.env.DV_AGENT_TEST_MODAL!=='1'?{}:modalCredentials,()=>emit()));
  const prepareModal=()=>{void host.sandbox.initialize().catch(()=>{});};
  tabs.selectionChanged=()=>{if(tabs.side)prepareModal();void host.clearImages();if(findOverlayOpen)setFindOverlayOpen(false);if(contextMenuOpen)setContextMenuOpen(false);emit();};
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
  service=new DesktopApplication(repository,backend,()=>emit(),()=>host.reset(),id=>host.revokeMcp(id),skillResources,images,toolResults,runId=>host.finish(runId),artifacts,async file=>{const error=await shell.openPath(path.normalize(file));if(error)throw new Error(`无法用系统默认应用打开该文件：${error}`);return '';},file=>shell.showItemInFolder(path.normalize(file)),async file=>{
    const choice=await dialog.showSaveDialog(win,{title:'保存文件副本',defaultPath:path.basename(file)});
    if(choice.canceled||!choice.filePath)return false;
    await copyFile(file,choice.filePath);
    return true;
  });
  service.setProfileContext(currentProfile?.id??'');
  const builtinTools=[
    ...browserTools.map(t=>({name:t.function.name,description:t.function.description,sourceType:'builtin',sourceLabel:t.function.name==='readImage'?'内置 · 图片':'内置 · 浏览器'})),
    {name:'skill_read',description:'按需读取已启用技能的 SKILL.md 或目录内文本资源',sourceType:'builtin',sourceLabel:'内置 · 技能'},
    {name:'tool_result_read',description:'按句柄分段读取或按关键词检索已外存的大型工具返回结果',sourceType:'builtin',sourceLabel:'内置 · 任务'},
    {name:'task_state_read',description:'读取本轮及同一对话此前的模型任务笔记',sourceType:'builtin',sourceLabel:'内置 · 任务'},
    {name:'task_state_update',description:'完整替换本轮模型任务笔记，结论仍需工具验证',sourceType:'builtin',sourceLabel:'内置 · 任务'},
    {name:'artifact_write',description:'将 HTML、CSS、Markdown、JSON 等交付产物写入受控会话产物目录并返回 artifact:// 预览地址',sourceType:'builtin',sourceLabel:'内置 · 产物'},
    {name:'artifact_edit',description:'对当前会话产物目录中已有的文本产物执行局部精确替换（避免全量重写或脚本修补）',sourceType:'builtin',sourceLabel:'内置 · 产物'},
    {name:'artifact_read',description:'分段读取当前会话产物目录中的文本产物内容',sourceType:'builtin',sourceLabel:'内置 · 产物'},
    {name:'artifact_list',description:'列出当前会话产物目录中已生成的所有交付文件',sourceType:'builtin',sourceLabel:'内置 · 产物'},
    {name:'doc_read',description:'结构化读取 PDF、Word(.docx)、Excel(.xlsx) 或 PPT(.pptx) 文档内容',sourceType:'builtin',sourceLabel:'内置 · 文档'},
    {name:'doc_write',description:'生成结构化 Word(.docx)、Excel(.xlsx)、PPT(.pptx) 或 PDF(.pdf) 文档并写入受控产物目录',sourceType:'builtin',sourceLabel:'内置 · 文档'},
    {name:'workspace_exec',description:'在 Modal 沙箱运行 Python 分析。用户确认后发送本次代码和选中的输入文件，并返回声明的产物。',sourceType:'builtin',sourceLabel:'内置 · 执行'}
  ];
  const snapshot=async()=>{
    const [state,activeRuns]=await Promise.all([service.snapshot(),service.activeRunsSnapshot()]);
    const hostMap=new Map(host.activeRuns.map(a=>[a.runId,a]));
    const runs=activeRuns.map((r:any)=>{
      const h=hostMap.get(r.runId);
      return h?{...r,chatId:h.chatId,tabId:h.target.tabId,browserVisibleActive:Boolean(h.browserVisibleActive)}:r;
    });
    const activeTab=tabs.items.find(t=>t.id===tabs.active);
    const activeChatId=activeTab?.chatId||undefined;
    const running=runs.find((r:any)=>(activeChatId&&r.chatId===activeChatId)||r.tabId===tabs.active)??null;
    const perm=host.permissionFor(tabs.active,activeChatId);
    const settingsOpen=!!activeTab&&isInternalUrl(activeTab.url);
    return {...state,...(development?{development:true}:{}),window:{maximized:win.isMaximized()},tabs:tabs.state().map(tab=>({...tab,ownerRunId:host.ownerOf(tab.id)?.runId})),active:tabs.active,activeTabChatId:activeTab?.chatId??'',side:tabs.side,sideWidth:tabs.sideWidth,settingsOpen,findOpen:tabs.findOpen,bookmarked:!!activeTab?.url&&!settingsOpen&&bookmarkedUrls.has(activeTab.url),running,runs,builtinTools,
      aiFloating:!!aiFloatWin&&!aiFloatWin.isDestroyed(),aiFloatPinned,
      sandboxPreparation:host.sandbox.preparationStatus,
      downloads:downloads.list(),downloadsOpen,
      permission:perm?{id:perm.id,runId:perm.runId,tabId:perm.tabId,chatId:perm.chatId,scope:perm.scope,detail:perm.detail}:null,
      pendingPermissions:host.pendingPermissions(),
      profile:currentProfile,profiles,incognito:false,needsProfileOnboarding,browserPrefs:{...currentSearchEngine(),...autofillAndDownloadPrefs,defaultDownloadDir:app.getPath('downloads')},
      backend:{status:backend.status,message:service.message}};
  };
  let knownDownloadIds=new Set<string>();
  const downloads=new DownloadManager(()=>activeDownloadDir(),()=>{
    const list=downloads.list();
    let startedNew=false;
    for(const item of list){if(!knownDownloadIds.has(item.id)){knownDownloadIds.add(item.id);if(item.state==='progressing')startedNew=true;}}
    if(!list.length&&downloadsOpen){downloadsOpen=false;downloadsView.setVisible(false);}
    else if(startedNew){setDownloadsOpen(true);return;}
    emit();
  },file=>shell.openPath(file),file=>shell.showItemInFolder(file),message=>emit({type:'error',message}),()=>autofillAndDownloadPrefs.downloadAskSave);
  const getId=(value:any)=>{if(typeof value!=='string'||value.length>100)throw new Error('无效 ID');return value;};
  const aiMethods=new Set(['model.save','model.remove','model.test','skill.toggle','skill.read','skill.remove','mcp.save','mcp.tools.classify','mcp.test','mcp.toggle','mcp.remove','tools.limit','execution.limits','chat.new','chat.remove','chat.removeMany','chat.compact','chat.pin','chat.list','chat.get','chat.select','run.list','run.get','run.plan.confirm','run.interaction.respond','run.handoff.start','artifact.open','artifact.reveal','artifact.saveCopy']);
  const downloadMethods=new Set(['state','download.cancel','download.open','download.reveal','download.clear','downloads.toggle','downloads.resize']);
  const omniboxMethods=new Set(['omnibox.pick','omnibox.preview','omnibox.close','omnibox.hold','omnibox.remove']);
  const findMethods=new Set(['find.query','find.open']);
  const bookmarkMethods=new Set(['bookmark.save','bookmark.toggle','bookmark.remove','bookmark.folder.create','bookmark.popover']);
  const passwordMethods=new Set(['login.save','login.neverSave','login.prompt.close']);
  const menuMethods=new Set(['browser.menu','tab.new','tab.zoom','devtools.toggle','find.open','downloads.toggle','settings','window.newIncognito']);
  const contextMethods=new Set(['context.action','context.close']);
  const sideResizeMethods=new Set(['side.resize','side.resize.end']);
  const frameMatchesOrigin=(frameUrl:string|undefined,rawOrigin:unknown)=>{
    if(!frameUrl||typeof rawOrigin!=='string')return false;
    try{const u=new URL(frameUrl);return (u.protocol==='http:'||u.protocol==='https:')&&u.origin===rawOrigin;}catch{return false;}
  };
  ipcMain.on('page:login-submit',(event,payload)=>{
    if(quitting||!currentProfile||!autofillAndDownloadPrefs.passwordSavePrompt)return;
    if(!frameMatchesOrigin(event.senderFrame?.url,payload?.origin))return;
    const tab=tabs.items.find(t=>t.view.webContents===event.sender);
    if(!tab)return;
    void passwords.stageSubmission(tab.id,currentProfile.id,payload??{}).catch(()=>{});
  });
  ipcMain.handle('page:login-candidates',async(event,payload)=>{
    if(quitting||!currentProfile||!autofillAndDownloadPrefs.passwordAutoFill)return {items:[],neverSave:false};
    if(!frameMatchesOrigin(event.senderFrame?.url,payload?.origin))return {items:[],neverSave:false};
    const tab=tabs.items.find(t=>t.view.webContents===event.sender);
    if(!tab)return {items:[],neverSave:false};
    return passwords.candidates(currentProfile.id,payload?.origin);
  });
  ipcMain.handle('page:login-fill',async(event,payload)=>{
    if(quitting||!currentProfile)return null;
    if(!frameMatchesOrigin(event.senderFrame?.url,payload?.origin))return null;
    const tab=tabs.items.find(t=>t.view.webContents===event.sender);
    if(!tab)return null;
    const res=await passwords.reveal(currentProfile.id,String(payload?.id??''),true).catch(()=>null);
    if(!res||res.origin!==String(payload?.origin??''))return null;
    return {username:res.username,password:res.password};
  });
  ipcMain.handle('app:invoke',async(event,method:string,args:any={})=>{
    if(quitting)return;
    const incognitoHandler=incognitoHandlers.get(event.sender);
    if(incognitoHandler){
      if(event.senderFrame!==event.sender.mainFrame)throw new Error('Untrusted caller');
      if(!args||typeof args!=='object'||Array.isArray(args))throw new Error('无效参数');
      return incognitoHandler(method,args,event.senderFrame);
    }
    if(event.sender===historyConfirmation.view.webContents){
      return historyConfirmation.handleInvoke(event.sender,event.senderFrame,method,args);
    }
    const isMain=event.sender===win.webContents&&event.senderFrame===win.webContents.mainFrame;
    const isAiFloat=!!aiFloatWin&&!aiFloatWin.isDestroyed()&&event.sender===aiFloatWin.webContents&&event.senderFrame===aiFloatWin.webContents.mainFrame;
    const isDownloads=event.sender===downloadsView.webContents&&event.senderFrame===downloadsView.webContents.mainFrame;
    const isOmnibox=event.sender===omniboxView.webContents&&event.senderFrame===omniboxView.webContents.mainFrame;
    const isFind=event.sender===findView.webContents&&event.senderFrame===findView.webContents.mainFrame;
    const isBookmark=event.sender===bookmarkView.webContents&&event.senderFrame===bookmarkView.webContents.mainFrame;
    const isPasswordPrompt=event.sender===passwordPromptView.webContents&&event.senderFrame===passwordPromptView.webContents.mainFrame;
    const isBrowserMenu=event.sender===browserMenuView.webContents&&event.senderFrame===browserMenuView.webContents.mainFrame;
    const isContextMenu=event.sender===contextMenuView.webContents&&event.senderFrame===contextMenuView.webContents.mainFrame;
    const isImagePreview=event.sender===imagePreviewView.webContents&&event.senderFrame===imagePreviewView.webContents.mainFrame;
    const isDragShield=event.sender===dragShieldView.webContents&&event.senderFrame===dragShieldView.webContents.mainFrame;
    if(!isMain&&!isAiFloat&&!(isDownloads&&downloadMethods.has(method))&&!(isOmnibox&&omniboxMethods.has(method))&&!(isFind&&findMethods.has(method))&&!(isBookmark&&bookmarkMethods.has(method))&&!(isPasswordPrompt&&passwordMethods.has(method))&&!(isBrowserMenu&&menuMethods.has(method))&&!(isContextMenu&&contextMethods.has(method))&&!(isImagePreview&&method==='image.preview.close')&&!(isDragShield&&sideResizeMethods.has(method)))throw new Error('Untrusted caller');
    if(!args||typeof args!=='object'||Array.isArray(args))throw new Error('无效参数');
    if(method==='model.key.get'||method==='mcp.secrets.get')return service.request(method,args);
    if(method==='dev.restore'&&development)return dev?.restore()??null;
    if(method==='dev.ready'&&development)return dev?.rendererReady()??false;
    if(dev?.updating&&['chat.send','run.start','backend.restart'].includes(method))throw new Error('开发代码正在更新，请稍后重试');
    switch(method){
      case 'state':return snapshot();
      case 'history.confirm.delete':{
        if(!isMain||profileChanging||args.expectedProfileId!==(currentProfile?.id??''))return false;
        stopSideDrag();
        setDownloadsOpen(false);setOmniboxOpen(false);setFindOverlayOpen(false);setBookmarkOpen(false);
        setContextMenuOpen(false);setBrowserMenuOpen(false);setImagePreviewOpen(false);setPasswordPromptOpen(false);
        return historyConfirmation.ask(args);
      }
      case 'tab.new':return tabs.create(typeof args?.url==='string'&&args.url?address(args.url):'');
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
      case 'cert.proceed':return tabs.proceedUnsafe(typeof args.tabId==='string'&&args.tabId?args.tabId:undefined);
      case 'cert.back':tabs.backToSafety(typeof args.tabId==='string'&&args.tabId?args.tabId:undefined);return true;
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
      case 'history.list':return !currentProfile?{items:[]}:repository.call('historyList',{...args,profileId:currentProfile.id});
      case 'history.remove':return !currentProfile?true:repository.call('historyRemove',{...args,profileId:currentProfile.id});
      case 'history.clear':return !currentProfile?true:repository.call('historyClear',{profileId:currentProfile.id});
      case 'searchHistory.list':return !currentProfile?{items:[]}:repository.call('searchHistoryList',{...args,profileId:currentProfile.id});
      case 'searchHistory.remove':return !currentProfile?true:repository.call('searchHistoryRemove',{...args,profileId:currentProfile.id});
      case 'searchHistory.clear':return !currentProfile?true:repository.call('searchHistoryClear',{profileId:currentProfile.id});
      case 'bookmark.list':return !currentProfile?{folders:[],items:[]}:repository.call('bookmarkList',{...args,profileId:currentProfile.id});
      case 'bookmark.save':{if(!currentProfile)throw new Error('无痕模式不支持保存书签');const res=await repository.call('bookmarkSave',{...args,profileId:currentProfile.id});await syncBookmarkedUrls();emit();return res;}
      case 'bookmark.toggle':{if(!currentProfile)throw new Error('无痕模式不支持保存书签');const res=await repository.call('bookmarkToggle',{...args,profileId:currentProfile.id});await syncBookmarkedUrls();emit();return res;}
      case 'bookmark.remove':{if(!currentProfile)return false;const res=await repository.call('bookmarkRemove',{...args,profileId:currentProfile.id});await syncBookmarkedUrls();emit();return res;}
      case 'bookmark.move':{if(!currentProfile)return false;const res=await repository.call('bookmarkMove',{...args,profileId:currentProfile.id});emit();return res;}
      case 'bookmark.folder.create':{if(!currentProfile)throw new Error('无痕模式不支持新建文件夹');const res=await repository.call('bookmarkFolderCreate',{...args,profileId:currentProfile.id});emit();return res;}
      case 'bookmark.folder.rename':{if(!currentProfile)return false;const res=await repository.call('bookmarkFolderRename',{...args,profileId:currentProfile.id});emit();return res;}
      case 'bookmark.folder.remove':{if(!currentProfile)return false;const res=await repository.call('bookmarkFolderRemove',{...args,profileId:currentProfile.id});await syncBookmarkedUrls();emit();return res;}
      case 'bookmark.popover':{
        if(!args.open){setBookmarkOpen(false);return false;}
        if(!currentProfile)return false;
        const active=tabs.items.find(t=>t.id===tabs.active);
        if(!active?.url||isInternalUrl(active.url))return false;
        setDownloadsOpen(false);setOmniboxOpen(false);setBrowserMenuOpen(false);
        const already=bookmarkedUrls.has(active.url);
        if(!already){await repository.call('bookmarkSave',{profileId:currentProfile.id,url:active.url,title:active.title,folderId:`${currentProfile.id}:bar`});await syncBookmarkedUrls();emit();}
        const [saved,list]=await Promise.all([repository.call('bookmarkGet',{profileId:currentProfile.id,url:active.url}),repository.call('bookmarkList',{profileId:currentProfile.id})]);
        if(!bookmarkView.webContents.isDestroyed())bookmarkView.webContents.send('app:event',{type:'bookmark-data',url:active.url,title:saved?.title??active.title,folderId:saved?.folderId??`${currentProfile.id}:bar`,folders:list?.folders??[],isNew:!already});
        setBookmarkOpen(true,args.anchorRight);
        return true;
      }
      case 'profile.list':return profiles;
      case 'profile.create':return changeProfile(async()=>{
        if(currentProfile)await tabStore.save();
        const created=await repository.call('profileCreate',args);
        profiles=await repository.call('profileList');
        currentProfile=created;needsProfileOnboarding=false;
        await tabStore.load(created.id);
        service.setProfileContext(created.id);
        await syncBookmarkedUrls();
        tabs.resetForProfile();emit();
        return created;
      });
      case 'profile.update':{
        const updated=await repository.call('profileUpdate',args);
        profiles=await repository.call('profileList');
        if(currentProfile?.id===updated.id)currentProfile=updated;
        emit();return updated;
      }
      case 'profile.select':return changeProfile(async()=>{
        if(currentProfile)await tabStore.save();
        const selected=await repository.call('profileSelect',{id:getId(args.id)});
        profiles=await repository.call('profileList');
        currentProfile=selected;needsProfileOnboarding=false;
        await tabStore.load(selected.id);
        service.setProfileContext(selected.id);
        await syncBookmarkedUrls();
        tabs.resetForProfile();emit();
        return selected;
      });
      case 'window.newIncognito':{
        openIncognitoWindow();
        return true;
      }
      case 'profile.delete':return changeProfile(async()=>{
        const targetId=getId(args.id);
        const res=await repository.call('profileDelete',{id:targetId});
        const partFolder=String(res.partitionName||'').replace(/^persist:/,'');
        for(const cid of res.deletedChatIds??[]){
          await images.removeChat(cid).catch(()=>{});
          await toolResults.removeChat(cid).catch(()=>{});
          await artifacts.removeChat(cid).catch(()=>{});
        }
        profiles=await repository.call('profileList');
        currentProfile=res.nextActiveProfileId?profiles.find(p=>p.id===res.nextActiveProfileId)??profiles[0]??null:null;
        needsProfileOnboarding=!currentProfile;
        if(currentProfile){await tabStore.load(currentProfile.id);service.setProfileContext(currentProfile.id);}
        else{tabStore.tabs={urls:[],items:[],active:0};tabStore.profileId='';service.setProfileContext('');}
        await syncBookmarkedUrls();
        tabs.resetForProfile();emit();
        if(partFolder){
          const targetSess=session.fromPartition(`persist:${partFolder}`);
          await targetSess.clearStorageData().catch(()=>{});
          await targetSess.clearCache().catch(()=>{});
          await rm(path.join(profile,'Partitions',partFolder),{recursive:true,force:true}).catch(()=>{});
        }
        return res;
      });
      case 'browser.prefs.setSearchEngine':{
        const saved=await repository.call('searchEngineSet',args);
        configureSearchEngine(saved.engine,saved.customUrl);
        emit();return saved;
      }
      case 'browser.prefs.setAutofill':{
        const saved=await repository.call('autofillPrefsSet',args);
        autofillAndDownloadPrefs.passwordSavePrompt=saved.passwordSavePrompt!==false;
        autofillAndDownloadPrefs.passwordAutoFill=saved.passwordAutoFill!==false;
        emit();return saved;
      }
      case 'browser.prefs.setDownloads':{
        const nextDir=typeof args.downloadDir==='string'?args.downloadDir.trim():undefined;
        if(nextDir){
          try{await mkdir(nextDir,{recursive:true});await access(nextDir,fsConstants.W_OK);}
          catch{throw new Error('所选下载目录不存在或不可写入');}
        }
        const saved=await repository.call('downloadPrefsSet',{
          ...(nextDir!==undefined?{downloadDir:nextDir}:{}),
          ...(typeof args.askSave==='boolean'?{askSave:args.askSave}:{})
        });
        autofillAndDownloadPrefs.downloadDir=saved.downloadDir||'';
        autofillAndDownloadPrefs.downloadAskSave=!!saved.downloadAskSave;
        emit();return saved;
      }
      case 'browser.downloads.chooseDir':{
        const result=await dialog.showOpenDialog(win,{
          title:'选择默认下载位置',
          defaultPath:activeDownloadDir(),
          properties:['openDirectory','createDirectory']
        });
        if(result.canceled||!result.filePaths?.[0])return null;
        const chosen=result.filePaths[0];
        try{await mkdir(chosen,{recursive:true});await access(chosen,fsConstants.W_OK);}
        catch{throw new Error('所选下载目录不可写入');}
        const saved=await repository.call('downloadPrefsSet',{downloadDir:chosen});
        autofillAndDownloadPrefs.downloadDir=saved.downloadDir||'';
        emit();return saved;
      }
      case 'browser.downloads.openDir':{
        const dir=activeDownloadDir();
        await mkdir(dir,{recursive:true});
        await shell.openPath(dir);
        return true;
      }
      case 'login.list':return passwords.list(currentProfile?.id??'',typeof args.query==='string'?args.query:'');
      case 'login.reveal':{const r=await passwords.reveal(currentProfile?.id??'',getId(args.id),false);return r.password;}
      case 'login.save':{const res=await passwords.save(currentProfile?.id??'',{id:args.id,origin:String(args.origin??''),username:String(args.username??''),password:String(args.password??'')});emit();return res;}
      case 'login.neverSave':{const res=await passwords.neverSave(currentProfile?.id??'',String(args.origin??''));emit();return res;}
      case 'login.remove':{const res=await passwords.remove(currentProfile?.id??'',getId(args.id));emit();return res;}
      case 'login.prompt.close':setPasswordPromptOpen(false);return true;
      case 'browser.clearData':{
        const range=String(args.range??'all');
        const partition=activePartition();
        const nowTs=Date.now();
        const offsets:Record<string,number>={hour:3600e3,day:86400e3,week:7*86400e3,month:28*86400e3,all:nowTs};
        const since=range==='all'?0:Math.max(0,nowTs-(offsets[range]??nowTs));
        if(currentProfile){
          await repository.call('clearBrowserData',{profileId:currentProfile.id,since,history:!!args.history,searchHistory:!!args.searchHistory,passwords:!!args.passwords});
        }
        const sess=session.fromPartition(partition);
        if(args.cache)await sess.clearCache();
        if(args.cookies)await sess.clearStorageData();
        emit();return true;
      }
      case 'context.close':setContextMenuOpen(false);return true;
      case 'context.action':{
        const ctx=contextMenuState;
        const actionId=typeof args.id==='string'?args.id:'';
        setContextMenuOpen(false);
        if(!ctx||!actionId)return false;
        const tab=tabs.items.find(t=>t.id===ctx.tabId);
        if(!tab||tab.view.webContents.isDestroyed())return false;
        const wc=tab.view.webContents;
        switch(actionId){
          case 'open-link-tab':if(ctx.linkHref)tabs.create(ctx.linkHref,{afterId:ctx.tabId});return true;
          case 'copy-link':if(ctx.linkHref)clipboard.writeText(ctx.linkHref);return true;
          case 'copy-image':wc.copyImageAt(ctx.x,ctx.y);return true;
          case 'copy-image-url':if(ctx.srcURL)clipboard.writeText(ctx.srcURL);return true;
          case 'copy':wc.copy();return true;
          case 'cut':wc.cut();return true;
          case 'paste':wc.paste();return true;
          case 'search-selection':if(ctx.selected)tabs.create(searchURL(ctx.selected),{afterId:ctx.tabId});return true;
          case 'back':if(wc.navigationHistory.canGoBack())wc.navigationHistory.goBack();return true;
          case 'forward':if(wc.navigationHistory.canGoForward())wc.navigationHistory.goForward();return true;
          case 'reload':if(tab.url)void tabs.reload(ctx.tabId);return true;
          case 'inspect':wc.inspectElement(ctx.x,ctx.y);return true;
          case 'ask-ai':{
            prepareModal();
            if(tabs.active!==ctx.tabId)tabs.select(ctx.tabId);
            if(!aiFloatWin||aiFloatWin.isDestroyed()){
              if(!tabs.side)tabs.side=true;
              tabs.layout();
              emit();
              if(!win.isDestroyed())win.webContents.focus();
            }else{
              aiFloatWin.show();aiFloatWin.focus();
            }
            const promptText=ctx.selected?`关于以下内容：\n> ${ctx.selected}\n\n请帮我`:'';
            emit({type:'ask-ai',tabId:ctx.tabId,text:promptText});
            return true;
          }
          default:return false;
        }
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
      case 'omnibox.hold':omniboxHold=!!args.hold;return omniboxHold;
      case 'omnibox.open':{
        if(!args.open){if(!omniboxHold)setOmniboxOpen(false);return;}
        const query=typeof args.query==='string'?args.query:'';
        if(Number.isFinite(args.x)&&Number.isFinite(args.y)&&Number.isFinite(args.width)){
          omniboxBounds={x:Number(args.x)-20,y:Number(args.y)-6,width:Number(args.width)+40,height:Number(args.height)||320};
        }
        await refreshOmnibox(query);return;
      }
      case 'omnibox.remove':{
        if(currentProfile&&typeof args.id==='string'&&args.id&&args.id.length<=100){
          const method=args.kind==='search'?'searchHistoryRemove':'historyRemove';
          await repository.call(method,{id:args.id,profileId:currentProfile.id});
          await refreshOmnibox(lastOmniboxQuery);
        }
        return true;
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
      case 'side':{
        if(args.open&&!tabs.side)prepareModal();
        tabs.side=!!args.open;tabs.layout();if(findOverlayOpen)positionFind();emit();return;
      }
      case 'side.resize.start':{
        if(historyConfirmation.open)return false;
        if(!tabs.side||win.isDestroyed())return tabs.sideWidth;
        const [w]=win.getContentSize();
        const startWidth=tabs.effectiveSideWidth(w)||tabs.sideWidth;
        const maxWidth=Math.min(MAX_SIDE_WIDTH,Math.max(MIN_SIDE_WIDTH,w-MIN_WORKSPACE_WIDTH-SASH_WIDTH));
        sideDragActive=true;
        win.contentView.addChildView(dragShieldView);
        positionDragShield();
        dragShieldView.setVisible(true);
        if(!dragShieldView.webContents.isDestroyed())dragShieldView.webContents.send('app:event',{type:'side-drag-start',startScreenX:Number(args.startScreenX)||0,startWidth,contentWidth:w,minWidth:MIN_SIDE_WIDTH,maxWidth,sashWidth:SASH_WIDTH});
        return startWidth;
      }
      case 'side.resize':{
        if(!Number.isFinite(args.width))return tabs.sideWidth;
        const [w]=win.getContentSize();
        tabs.sideWidth=clampSideWidth(Number(args.width),w);
        tabs.layout();
        if(findOverlayOpen)positionFind();
        const effective=tabs.effectiveSideWidth(w)||tabs.sideWidth;
        if(!win.webContents.isDestroyed())win.webContents.send('app:event',{type:'side-width',width:effective});
        if(args.commit)emit();
        return effective;
      }
      case 'side.resize.end':{
        stopSideDrag(Number(args.width),!args.cancel);
        return tabs.sideWidth;
      }
      case 'ai.float':{
        if(args.open){
          prepareModal();
          tabs.side=false;tabs.layout();
          if(!aiFloatWin||aiFloatWin.isDestroyed()){
            aiFloatWin=new BrowserWindow({width:aiFloatBounds.width,height:aiFloatBounds.height,minWidth:340,minHeight:460,frame:false,alwaysOnTop:aiFloatPinned,backgroundColor:'#fcfdfd',webPreferences:{preload:path.join(__dirname,'panel-preload.js'),contextIsolation:true,nodeIntegration:false,sandbox:true}});
            aiFloatWin.webContents.setWindowOpenHandler(()=>({action:'deny'}));
            aiFloatWin.webContents.on('will-navigate',e=>e.preventDefault());
            aiFloatWin.on('resize',()=>{if(aiFloatWin&&!aiFloatWin.isDestroyed()){const [fw,fh]=aiFloatWin.getSize();aiFloatBounds={width:fw,height:fh};}});
            aiFloatWin.on('closed',()=>{aiFloatWin=undefined;emit();});
            await aiFloatWin.loadFile(path.join(__dirname,'../ui/index.html'),{query:{mode:'ai-float'}});
            void aiFloatWin.webContents.setVisualZoomLevelLimits(1,1).catch(()=>{});
          }else{
            aiFloatWin.setAlwaysOnTop(aiFloatPinned);
            aiFloatWin.show();aiFloatWin.focus();
          }
        }else{
          if(aiFloatWin&&!aiFloatWin.isDestroyed())aiFloatWin.close();
          if(args.dock){prepareModal();tabs.side=true;tabs.layout();if(!win.isDestroyed()){if(win.isMinimized())win.restore();win.show();win.focus();}}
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
          const target=sec==='history'?'dv://history':sec==='bookmarks'?'dv://bookmarks':sec==='passwords'?'dv://passwords':sec?`dv://settings/${sec}`:'dv://settings';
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
      case 'chat.stop':{
        const targetTabId=typeof args.tabId==='string'?args.tabId:tabs.active;
        const targetRun=typeof args.runId==='string'?host.activeRuns.find(a=>a.runId===args.runId):host.activeRuns.find(a=>a.target.tabId===targetTabId);
        if(targetRun)host.cancel(targetRun.runId);
        return service.request('chat.stop',targetRun?{runId:targetRun.runId}:{tabId:targetTabId});
      }
      case 'download.cancel':return downloads.cancel(getId(args.id));
      case 'download.open':return downloads.open(getId(args.id));
      case 'download.reveal':return downloads.reveal(getId(args.id));
      case 'download.clear':return downloads.clear();
      case 'downloads.toggle':return setDownloadsOpen(args.open===undefined?!downloadsOpen:!!args.open,args.anchorRight);
      case 'downloads.resize':if(Number.isFinite(args.height)){downloadsHeight=Math.max(72,Math.min(390,Number(args.height)));if(downloadsOpen)positionDownloads();}return;
    }
    if(method==='chat.send'||method==='run.start'){
      if(!tabs.side&&!aiFloatWin)prepareModal();
      const tab=tabs.get(typeof args.tabId==='string'&&args.tabId?args.tabId:undefined);
      const isHttp=/^https?:/.test(tab.url);
      let sourceOrigin='';
      if(isHttp){try{sourceOrigin=new URL(tab.url).origin;}catch{}}
      const sourceMeta=isHttp?{sourceUrl:tab.url,sourceTitle:tab.title,sourceOrigin}:{};
      let chatId=typeof args.chatId==='string'&&args.chatId?args.chatId:(tab.chatId||'');
      if(!chatId){
        chatId=await service.request('chat.new',sourceMeta);
      }
      if(tab.chatId!==chatId){tab.chatId=chatId;tabs.persist();}
      const sharedTabIds=Array.isArray(args.sharedTabIds)?args.sharedTabIds.filter((id:unknown):id is string=>typeof id==='string'&&Boolean(id.trim())):[];
      const tabContext=buildTabContext(tabs.state(),tab.id,sharedTabIds);
      const outcome=await service.request(method,{...args,chatId,tabId:tab.id,tabUrl:tab.url,tabContext,...sourceMeta});
      return outcome&&typeof outcome==='object'?{...outcome,chatId}:outcome;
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
    if(method==='chat.new'){
      const id=await service.request(method,args,30000);
      const tab=tabs.items.find(t=>t.id===(typeof args.tabId==='string'?args.tabId:tabs.active));
      if(tab){tab.chatId=id;tabs.persist();emit();}
      return id;
    }
    if(method==='chat.select'){
      const res=await service.request(method,args,30000);
      const tab=tabs.items.find(t=>t.id===(typeof args.tabId==='string'?args.tabId:tabs.active));
      if(tab&&typeof args.id==='string'){tab.chatId=args.id;tabs.persist();emit();}
      return res;
    }
    if(method==='chat.remove'||method==='chat.removeMany'){
      if(profileChanging||!currentProfile)throw new Error('当前身份不可用，请重新确认');
      const single=method==='chat.remove';
      const removedIds=new Set(await service.deleteChats(args,single));
      let touched=false;
      for(const tab of tabs.items){
        if(tab.chatId&&removedIds.has(tab.chatId)){tab.chatId='';touched=true;}
      }
      if(touched){tabs.persist();emit();}
      return single?true:removedIds.size;
    }
    if(aiMethods.has(method))return service.request(method,args,method==='mcp.test'?45000:30000);
    throw new Error('未知应用操作');
  });
  ensurePartition(activePartition());
  win.webContents.setWindowOpenHandler(()=>({action:'deny'}));win.webContents.on('will-navigate',event=>event.preventDefault());
  win.webContents.on('before-input-event',(event,input)=>{if(historyConfirmation.open||tabs.shortcut(input))event.preventDefault();});win.on('resize',()=>{tabs.layout();if(downloadsOpen)positionDownloads();if(findOverlayOpen)positionFind();if(bookmarkOpen)positionBookmark();if(passwordPromptOpen)positionPasswordPrompt();if(browserMenuOpen)positionBrowserMenu();if(contextMenuOpen)setContextMenuOpen(false);if(imagePreviewOpen)positionImagePreview();if(sideDragActive)positionDragShield();});
  win.on('blur',()=>{if(downloadsOpen)setDownloadsOpen(false);if(omniboxOpen)setOmniboxOpen(false);if(contextMenuOpen)setContextMenuOpen(false);if(sideDragActive)stopSideDrag(undefined,true);});
  win.on('closed',()=>{host.reset();tabs.destroy();if(aiFloatWin&&!aiFloatWin.isDestroyed())aiFloatWin.close();for(const v of [downloadsView,omniboxView,findView,bookmarkView,passwordPromptView,browserMenuView,contextMenuView,imagePreviewView,dragShieldView])if(!v.webContents.isDestroyed())v.webContents.close();});
  const restored={items:tabStore.tabs.items?.length?tabStore.tabs.items:tabStore.tabs.urls.map(url=>({url,chatId:'',sideOpen:false})),active:tabStore.tabs.active};
  for(const item of restored.items.length?restored.items:[{url:'',chatId:'',sideOpen:false}]){
    const href=/^https?:/.test(item.url)||isInternalUrl(item.url)?item.url:'';
    tabs.create(href,{chatId:item.chatId||'',sideOpen:!!item.sideOpen});
  }
  if(tabs.items[restored.active])tabs.select(tabs.items[restored.active].id);
  if(development)dev=await attachDevelopment({win,tabs,overlays:[downloadsView,omniboxView,findView,bookmarkView,browserMenuView,contextMenuView,imagePreviewView],busy:()=>service.busy||!!host.active||!!backend.state.running,
    restartBackend:async()=>{await service.stop();await service.start();emit();}});
  await win.loadFile(path.join(__dirname,'../ui/index.html'));
  if(tabs.side)prepareModal();
  await downloadsView.webContents.loadFile(path.join(__dirname,'../ui/downloads.html'));
  await omniboxView.webContents.loadFile(path.join(__dirname,'../ui/omnibox.html'));
  await findView.webContents.loadFile(path.join(__dirname,'../ui/find.html'));
  await bookmarkView.webContents.loadFile(path.join(__dirname,'../ui/bookmark.html'));
  await browserMenuView.webContents.loadFile(path.join(__dirname,'../ui/browser-menu.html'));
  await contextMenuView.webContents.loadFile(path.join(__dirname,'../ui/context-menu.html'));
  await imagePreviewView.webContents.loadFile(path.join(__dirname,'../ui/image-preview.html'));
  await dragShieldView.webContents.loadFile(path.join(__dirname,'../ui/resize-shield.html'));
  await passwordPromptView.webContents.loadFile(path.join(__dirname,'../ui/password-prompt.html'));
  for(const wc of [win.webContents,downloadsView.webContents,omniboxView.webContents,findView.webContents,bookmarkView.webContents,passwordPromptView.webContents,browserMenuView.webContents,contextMenuView.webContents,imagePreviewView.webContents,dragShieldView.webContents]){
    void wc.setVisualZoomLevelLimits(1,1).catch(()=>{});
  }
  void service.start().catch(()=>{}).finally(()=>dev?.ready());
}).catch(error=>{dialog.showErrorBox('DV-AGENT 启动失败',String(error.message));app.exit(1);});
app.on('before-quit',event=>{if(!quitting&&(backend||repository)){event.preventDefault();quitting=true;host?.reset();void (async()=>{if(service)await service.stop();if(tabStore)await tabStore.save();if(repository)await repository.close();})().catch(error=>dialog.showErrorBox('Data save failed',error.message)).finally(()=>app.quit());}});
app.on('window-all-closed',()=>app.quit());
