import { BrowserWindow, WebContentsView } from 'electron';
import { randomUUID } from 'node:crypto';
import path from 'node:path';
import type { TabStore } from './tab-store.js';
import { searchURL, SEARCH_ENGINES, currentSearchEngine } from './search-url.js';
import { CertificatePolicy, type CertErrorInfo } from './certificate-policy.js';
import { researchOrigin, researchUrl, sameSiteNavigation, startResearchNetwork } from './research-scope.js';

const INTERNAL_PAGES:Record<string,string>={
  'dv://settings':'设置',
  'dv://settings/models':'设置 - 模型',
  'dv://settings/skills':'设置 - 技能',
  'dv://settings/mcp':'设置 - MCP 服务',
  'dv://settings/tools':'设置 - 工具',
  'dv://settings/ai-general':'设置 - 外部服务',
  'dv://settings/browser':'设置 - 通用与隐私',
  'dv://settings/autofill':'设置 - 自动填充和密码',
  'dv://settings/downloads':'设置 - 下载设置',
  'dv://settings/profiles':'设置 - 身份管理',
  'dv://bookmarks':'书签',
  'dv://history':'历史记录',
  'dv://passwords':'密码管理'
};
export const isInternalUrl=(url:string)=>url in INTERNAL_PAGES;
export function isSearchInput(value:string):boolean{
  const trimmed=value.trim();
  if(!trimmed)return false;
  const lower=trimmed.toLowerCase().replace(/\/+$/,'');
  if(lower in INTERNAL_PAGES||/^artifact:\/\//i.test(trimmed)||/^https?:\/\//i.test(trimmed))return false;
  if(/^(localhost|\d+\.\d+\.\d+\.\d+)(:\d+)?([/?#]|$)/i.test(trimmed))return false;
  if(/^[\w.-]+\.[a-z]{2,}(:\d+)?([/?#]|$)/i.test(trimmed))return false;
  if(/^[a-zA-Z][\w+.-]*:/.test(trimmed))return false;
  return true;
}
export function address(value:string) {
  value=value.trim();if(!value)throw new Error('请输入网址或搜索词');
  const lower=value.toLowerCase().replace(/\/+$/,'');
  if(lower in INTERNAL_PAGES)return lower;
  if(/^artifact:\/\//i.test(value)){
    const url=new URL(value);
    if(url.hostname!=='chat'||url.username||url.password)throw new Error('无效产物预览地址');
    return url.href;
  }
  if(!/^https?:\/\//i.test(value)){
    if(/^(localhost|\d+\.\d+\.\d+\.\d+)(:\d+)?([/?#]|$)/i.test(value))value='http://'+value;
    else if(/^[\w.-]+\.[a-z]{2,}(:\d+)?([/?#]|$)/i.test(value))value='https://'+value;
    else if(/^[a-zA-Z][\w+.-]*:/.test(value))throw new Error('仅支持 HTTP(S) 或 artifact:// 网页');
    else value=searchURL(value);
  }
  const url=new URL(value);if(!['http:','https:'].includes(url.protocol)||url.username||url.password)throw new Error('仅支持 HTTP(S) 网页');return url.href;
}

export interface OmniboxDirectSuggestion {
  kind: 'navigate' | 'search-direct';
  title: string;
  url: string;
  query?: string;
}

export function buildOmniboxDirectSuggestion(rawQuery: string): OmniboxDirectSuggestion | null {
  const q = String(rawQuery ?? '').trim();
  if (!q) return null;
  if (!isSearchInput(q)) {
    try {
      const target = address(q);
      return { kind: 'navigate', title: target, url: target };
    } catch {}
  }
  const { engine } = currentSearchEngine();
  const engineLabel = engine === 'custom' ? '自定义搜索' : SEARCH_ENGINES[engine].name;
  return { kind: 'search-direct', query: q, title: q, url: `使用 ${engineLabel} 搜索` };
}
const MAX_FAVICON_BYTES=262144;
const DATA_IMAGE_RE=/^data:image\/(?:png|jpeg|jpg|gif|webp|x-icon|vnd\.microsoft\.icon|svg\+xml)(?:;[a-z0-9=+-]+)*;base64,[A-Za-z0-9+/=]+$/i;

/** Fetches and caches a safe `data:image/...` URI for a tab favicon URL. */
export async function fetchFaviconDataUrl(
  faviconUrl:string,
  fetcher:(url:string,init?:RequestInit)=>Promise<Response>,
  cache:Map<string,string>
):Promise<string>{
  const raw=String(faviconUrl??'').trim();
  if(!raw)return '';
  if(DATA_IMAGE_RE.test(raw)&&raw.length<=360000)return raw;
  let parsed:URL;
  try{parsed=new URL(raw);}catch{return '';}
  if(!['http:','https:'].includes(parsed.protocol))return '';
  const cached=cache.get(raw);
  if(cached!==undefined)return cached;
  try{
    const res=await fetcher(raw,{signal:AbortSignal.timeout(5000)});
    const mime=(res.headers.get('content-type')??'').split(';')[0].trim().toLowerCase();
    if(!res.ok||!mime.startsWith('image/')||Number(res.headers.get('content-length'))>MAX_FAVICON_BYTES){
      await res.body?.cancel().catch(()=>{});
      return '';
    }
    if(!res.body)return '';
    const reader=res.body.getReader();
    const buffer=Buffer.allocUnsafe(MAX_FAVICON_BYTES);
    let size=0;
    try{
      while(true){
        const {done,value}=await reader.read();
        if(done)break;
        if(size+value.byteLength>MAX_FAVICON_BYTES){
          await reader.cancel().catch(()=>{});
          return '';
        }
        buffer.set(value,size);
        size+=value.byteLength;
      }
    }finally{reader.releaseLock();}
    if(!size)return '';
    const dataUrl=`data:${mime};base64,${buffer.toString('base64',0,size)}`;
    if(cache.size>=100){const oldest=cache.keys().next().value;if(oldest!==undefined)cache.delete(oldest);}
    cache.set(raw,dataUrl);
    return dataUrl;
  }catch{return '';}
}

export const DEFAULT_SIDE_WIDTH = 480;
export const MIN_SIDE_WIDTH = 340;
export const MAX_SIDE_WIDTH = 840;
export const MIN_WORKSPACE_WIDTH = 320;
export const SASH_WIDTH = 3;

export function clampSideWidth(width: number, contentWidth?: number): number {
  const raw = Number.isFinite(width) ? Math.round(width) : DEFAULT_SIDE_WIDTH;
  const maxByWindow = typeof contentWidth === 'number' && contentWidth > 0
    ? Math.max(MIN_SIDE_WIDTH, contentWidth - MIN_WORKSPACE_WIDTH - SASH_WIDTH)
    : MAX_SIDE_WIDTH;
  const maxWidth = Math.min(MAX_SIDE_WIDTH, maxByWindow);
  return Math.max(MIN_SIDE_WIDTH, Math.min(maxWidth, raw));
}

export function sanitizeOrigin(rawUrl:unknown):string{
  if(typeof rawUrl!=='string'||!rawUrl.trim())return '';
  try{
    const parsed=new URL(rawUrl);
    return parsed.protocol==='http:'||parsed.protocol==='https:'?parsed.origin:'';
  }catch{
    return '';
  }
}

export const MAX_SHARED_TABS=10;

export interface TabContextEntry {
  id:string;
  origin:string;
  title?:string;
  active:boolean;
  shared?:boolean;
  revision?:number;
}

export interface SharedTabGrant {
  id:string;
  grantedOrigin:string;
}

export function buildTabContext(
  rawTabs:ReadonlyArray<{id?:unknown;url?:unknown;title?:unknown;hidden?:unknown;revision?:unknown}>,
  targetTabId:string,
  sharedGrants?:ReadonlyArray<SharedTabGrant|string>,
):TabContextEntry[]{
  const target=rawTabs.find(t=>String(t?.id??'')===targetTabId);
  if(!target)return [];
  const out:TabContextEntry[]=[{
    id:String(target.id??''),
    origin:sanitizeOrigin(target.url),
    active:true,
    ...(typeof target.revision==='number'?{revision:target.revision}:{}),
  }];
  if(!Array.isArray(sharedGrants)||!sharedGrants.length)return out;
  const seen=new Set<string>([out[0].id]);
  let sharedCount=0;
  for(const item of sharedGrants){
    if(sharedCount>=MAX_SHARED_TABS)break;
    const id=typeof item==='string'?item:String(item?.id??'');
    if(!id||seen.has(id))continue;
    const found=rawTabs.find(t=>String(t?.id??'')===id&&!t?.hidden);
    if(!found)continue;
    const origin=sanitizeOrigin(found.url);
    if(!origin)continue;
    if(typeof item!=='string'&&item.grantedOrigin&&item.grantedOrigin!==origin)continue;
    seen.add(id);
    sharedCount++;
    out.push({
      id,
      origin,
      ...(typeof found.title==='string'&&found.title.trim()?{title:found.title.trim().slice(0,120)}:{}),
      active:false,
      shared:true,
      ...(typeof found.revision==='number'?{revision:found.revision}:{}),
    });
  }
  return out;
}

export interface MainResponseInfo {url:string;statusCode:number;revision:number}
export interface Tab {id:string;view:WebContentsView;title:string;url:string;favicon:string;revision:number;error:string;certError?:CertErrorInfo|null;insecure?:boolean;chatId?:string;sideOpen?:boolean;hidden?:boolean;agentWork?:boolean;agentWorkOrigin?:string;agentTargetGuard?:(url:string)=>void;transient?:boolean;agentNavigationGuards?:number;researchReady?:Promise<void>;lastMainResponse?:MainResponseInfo;cdpTargetId?:string}

/** Resolves the authoritative Chromium CDP targetId for an Electron WebContents via Target.getTargetInfo. */
export async function resolveWebContentsTargetId(wc: Electron.WebContents): Promise<string> {
  if (!wc || wc.isDestroyed()) throw new Error('目标页面已销毁');
  const alreadyAttached = wc.debugger.isAttached();
  if (!alreadyAttached) wc.debugger.attach('1.3');
  try {
    const info = await wc.debugger.sendCommand('Target.getTargetInfo');
    const targetId = typeof info?.targetInfo?.targetId === 'string' ? info.targetInfo.targetId.trim() : '';
    if (!targetId) throw new Error('未能获取页面 CDP targetId');
    return targetId;
  } finally {
    if (!alreadyAttached) {
      try {
        if (wc.debugger.isAttached()) wc.debugger.detach();
      } catch {
        /* Page may have closed. */
      }
    }
  }
}
export class Tabs {
  items:Tab[]=[];active='';settings=false;findOpen=false;sideWidth=DEFAULT_SIDE_WIDTH;
  private faviconCache=new Map<string,string>();
  constructor(private win:BrowserWindow,private store:TabStore,private emit:()=>void,private closed:(id:string)=>void,private saveError:(error:Error)=>void=()=>{},private onViewCreated:()=>void=()=>{},private onViewFocus:()=>void=()=>{},private onVisit:(url:string,title:string,tabId?:string)=>void=()=>{},private onFindEvent:(event:any)=>void=()=>{},private onContextMenu?:(tabId:string,params:Electron.ContextMenuParams)=>void,private getPartition:()=>string=()=>'persist:browser',private onSearch:(query:string)=>void=()=>{},private onNewIncognito:()=>void=()=>{},private certPolicy:CertificatePolicy=new CertificatePolicy()){}
  get side(){return this.items.find(t=>t.id===this.active)?.sideOpen??false;}
  set side(value:boolean){const tab=this.items.find(t=>t.id===this.active);if(tab){tab.sideOpen=!!value;this.persist();}}
  effectiveSideWidth(contentWidth?:number){
    if(!this.side)return 0;
    const w=typeof contentWidth==='number'?contentWidth:(this.win.isDestroyed?.()?0:this.win.getContentSize()[0]);
    return clampSideWidth(this.sideWidth,w);
  }
  state(){return this.items.filter(t=>!t.hidden).map(t=>({id:t.id,title:t.title,url:t.url,favicon:t.favicon,revision:t.revision,error:t.error,certError:t.certError??null,insecure:!!t.insecure,chatId:t.chatId??'',sideOpen:!!t.sideOpen,loading:t.view.webContents.isLoading(),back:t.view.webContents.navigationHistory.canGoBack(),forward:t.view.webContents.navigationHistory.canGoForward()}));}
  get(id=this.active){const t=this.items.find(t=>t.id===id);if(!t)throw new Error('目标标签已关闭');return t;}
  async getCdpTargetId(id=this.active):Promise<string>{
    const t=this.get(id);
    const wc=t.view.webContents;
    if(wc.isDestroyed())throw new Error('目标标签已关闭');
    if(t.cdpTargetId)return t.cdpTargetId;
    const targetId=await resolveWebContentsTargetId(wc);
    t.cdpTargetId=targetId;
    return targetId;
  }
  create(url='',options?:{afterId?:string;chatId?:string;sideOpen?:boolean;activate?:boolean;hidden?:boolean;agentWork?:boolean;anonymousWork?:boolean;researchOrigins?:ReadonlySet<string>;researchUrls?:ReadonlySet<string>}) {
    const research=options?.researchOrigins;
    const partition=research||options?.anonymousWork?`task-${randomUUID()}`:this.getPartition();
    const view=new WebContentsView({webPreferences:{partition,...(research||options?.anonymousWork?{}:{preload:path.join(__dirname,'page-preload.js')}),contextIsolation:true,nodeIntegration:false,sandbox:true}});
    const isHidden=Boolean(options?.hidden);
    const t:Tab={id:randomUUID(),view,title:'新标签页',url:'',favicon:'',revision:0,error:'',certError:null,insecure:false,chatId:options?.chatId??'',sideOpen:!!options?.sideOpen,...(isHidden?{hidden:true}:{}),...(options?.agentWork?{agentWork:true}:{}),...(research||options?.anonymousWork?{transient:true}:{})};
    const afterIndex=options?.afterId?this.items.findIndex(item=>item.id===options.afterId):-1;
    if(afterIndex>=0)this.items.splice(afterIndex+1,0,t);else this.items.push(t);
    this.win.contentView.addChildView(view);view.setBackgroundColor('#ffffff');this.onViewCreated();
    const wc=view.webContents;
    let recordedRevision=-1;
    const recordVisit=()=>{if(!t.hidden&&!t.transient&&t.url&&/^https?:/.test(t.url)&&recordedRevision!==t.revision){recordedRevision=t.revision;this.onVisit(t.url,t.title||t.url,t.id);}};
    if(research){
      const session=wc.session;
      wc.setWebRTCIPHandlingPolicy('disable_non_proxied_udp');
      const network=startResearchNetwork(session,research,async targetUrl=>this.win.webContents.session.resolveProxy(targetUrl));
      t.researchReady=network.ready.then(()=>wc.isDestroyed()?undefined:wc.loadURL('about:blank').catch(()=>{}));
      session.setPermissionRequestHandler((_contents,_permission,answer)=>answer(false));
      session.setPermissionCheckHandler(()=>false);
      session.on('will-download',event=>event.preventDefault());
      session.webRequest.onBeforeRequest((request,answer)=>{
        let allowed=false;
        try{allowed=['GET','HEAD'].includes(request.method)&&research.has(researchOrigin(request.url))&&(!options?.researchUrls||request.resourceType!=='mainFrame'||options.researchUrls.has(researchUrl(request.url)));}catch{}
        answer({cancel:!allowed});
      });
      session.webRequest.onCompleted(details=>{
        if(details.resourceType==='mainFrame'&&details.webContentsId===wc.id){
          t.lastMainResponse={url:details.url,statusCode:details.statusCode,revision:t.revision};
        }
      });
      wc.once('destroyed',()=>{
        network.close();
        void session.clearStorageData().catch(()=>{});
        void session.closeAllConnections().catch(()=>{});
      });
    }else if(options?.anonymousWork){
      const session=wc.session;
      session.setPermissionRequestHandler((_contents,_permission,answer)=>answer(false));
      session.setPermissionCheckHandler(()=>false);
      session.on('will-download',event=>event.preventDefault());
      wc.once('destroyed',()=>{
        void session.clearStorageData().catch(()=>{});
        void session.closeAllConnections().catch(()=>{});
      });
    }else wc.on('focus',()=>this.onViewFocus());
    wc.on('page-title-updated',(_e,title)=>{t.title=title;recordVisit();this.emit();});
    wc.on('did-start-navigation',(_e,navUrl,_inPlace,main)=>{
      if(!main)return;
      const isInitialBlankBootstrap = !t.url && navUrl === 'about:blank';
      if(!isInitialBlankBootstrap)t.revision++;
      t.error='';t.certError=null;t.insecure=false;t.lastMainResponse=undefined;
      try{if(!t.url||new URL(navUrl).origin!==new URL(t.url).origin)t.favicon='';}catch{t.favicon='';}
      this.emit();
    });
    wc.on('page-favicon-updated',(_e,favicons)=>{
      if(research||!Array.isArray(favicons)||!favicons.length)return;
      const expectedRevision=t.revision;
      void (async()=>{
        for(const candidate of favicons){
          const dataUrl=await fetchFaviconDataUrl(candidate,(u,init)=>wc.session.fetch(u,init),this.faviconCache);
          if(dataUrl){
            if(!wc.isDestroyed()&&this.items.includes(t)&&t.revision===expectedRevision&&t.favicon!==dataUrl){t.favicon=dataUrl;this.emit();}
            break;
          }
        }
      })();
    });
    const update=()=>{t.url=wc.getURL();t.title=wc.getTitle()||t.url||'新标签页';t.insecure=this.certPolicy.isBypassed(wc.session,t.url);recordVisit();this.persist();this.emit();};
    wc.on('did-navigate',(_event,url,statusCode)=>{
      if(statusCode>0)t.lastMainResponse={url,statusCode,revision:t.revision};
      update();
    });wc.on('did-navigate-in-page',update);wc.on('did-stop-loading',update);
    wc.on('found-in-page',(_e,result)=>{if(t.id===this.active)this.onFindEvent({type:'find-result',activeMatchOrdinal:result.activeMatchOrdinal,matches:result.matches});});
    wc.on('context-menu',(_e,params)=>{
      if(!research&&this.onContextMenu)this.onContextMenu(t.id,params);
    });
    wc.on('did-start-loading',()=>this.emit());
    wc.on('did-fail-load',(_e,code,description,failedUrl,main)=>{
      if(main&&code!==-3){
        t.lastMainResponse=undefined;
        const cert=this.certPolicy.consumePendingError(wc.id,failedUrl||t.url,code,description);
        if(cert){
          t.certError=cert;
          t.insecure=false;
          t.error=`您的连接不是私密连接 (${cert.error})`;
        }else{
          t.certError=null;
          t.error=`页面加载失败 (${code}) ${description}`;
        }
        this.emit();
      }
    });
    wc.on('render-process-gone',()=>{t.error='页面进程已退出，请刷新';t.revision++;this.emit();});
    const httpOnly=(raw:string)=>{const href=address(raw);const u=new URL(href);if(u.protocol!=='http:'&&u.protocol!=='https:'&&u.protocol!=='artifact:')throw new Error('仅支持 HTTP(S) 或 artifact:// 链接');return href;};
    wc.on('will-navigate',(event,href)=>{
      try{
        const url=httpOnly(href);
        if(t.agentNavigationGuards)event.preventDefault();
        if(!research&&t.agentWork){
          if(t.agentWorkOrigin&&!sameSiteNavigation(t.agentWorkOrigin,url))event.preventDefault();
          t.agentTargetGuard?.(url);
        }
      }catch{event.preventDefault();}
    });
    wc.on('will-redirect',(event,href,_inPlace,main)=>{
      try{
        const url=httpOnly(href);
        if(main!==false&&t.agentWork)t.agentTargetGuard?.(url);
      }catch{event.preventDefault();}
    });
    wc.setWindowOpenHandler(({url})=>{if(!research&&!t.agentWork&&!t.agentNavigationGuards){try{const href=httpOnly(url);setImmediate(()=>this.create(href));}catch{}}return {action:'deny'};});
    if(!research)wc.on('before-input-event',(event,input)=>{if(this.shortcut(input)){event.preventDefault();}});
    if(!t.hidden&&options?.activate!==false)this.select(t.id);
    else if(t.hidden){this.layout();}
    else{this.layout();this.persist();this.emit();}
    if(url)void this.navigate(t.id,url).catch(()=>{});return t.id;
  }
  selectionChanged?:()=>void;
  publishBackground(id:string){
    const tab=this.get(id);
    if(tab.researchReady)throw new Error('调研标签页在后台运行');
    tab.hidden=false;
    tab.agentWork=false;
    delete tab.agentTargetGuard;
    delete tab.agentWorkOrigin;
    this.layout();this.persist();this.emit();
  }
  reveal(id:string){const t=this.get(id);if(t.hidden){t.hidden=false;}this.select(id);}
  select(id:string){const t=this.get(id);if(t.researchReady)throw new Error('调研标签页在后台运行');if(t.hidden)t.hidden=false;t.agentWork=false;if(this.active!==id)this.selectionChanged?.();this.active=id;this.settings=false;this.layout();this.persist();this.emit();}
  async navigate(id:string,value:string){
    const t=this.get(id);
    if(isSearchInput(value))this.onSearch(value.trim());
    const href=address(value);t.url=href;t.error='';t.certError=null;t.insecure=false;
    if(isInternalUrl(href)){t.title=INTERNAL_PAGES[href];t.favicon='';this.layout();this.persist();this.emit();return;}
    this.layout();this.emit();
    try{await t.view.webContents.loadURL(href);}catch(error:any){if(error.code!=='ERR_ABORTED'){const detail=(t.error&&t.error!=='页面加载失败，请检查地址及网络')?t.error:(error?.code?`页面加载失败 (${error.code})${error.message?` ${error.message}`:''}`:'页面加载失败，请检查地址及网络');t.error=detail;this.emit();throw new Error(detail);}}
  }
  /** Opens or focuses a Chrome-style internal browser tab (settings, bookmarks, history). */
  openInternal(url:string){
    const href=address(url);
    const group=href.startsWith('dv://settings')?'dv://settings':href;
    const existing=this.items.find(t=>t.url===group||(group==='dv://settings'&&t.url.startsWith('dv://settings')));
    if(existing){
      existing.url=href;existing.title=INTERNAL_PAGES[href];existing.error='';existing.certError=null;existing.insecure=false;
      this.select(existing.id);return existing.id;
    }
    return this.create(href);
  }
  /** Duplicates a tab immediately to its right. */
  duplicate(id:string){const t=this.get(id);return this.create(t.url,{afterId:t.id});}
  /** Reloads a specific tab normally when it has an active HTTP(S) URL. */
  reload(id=this.active){const t=this.get(id);if(t.url&&!isInternalUrl(t.url))t.view.webContents.reload();}
  /** Clears browser session HTTP cache and reloads the tab ignoring cache. */
  async reloadClearCache(id=this.active){
    const t=this.get(id);
    if(!t.url||isInternalUrl(t.url))return;
    const wc=t.view.webContents;
    await wc.session.clearCache();
    if(!wc.isDestroyed())wc.reloadIgnoringCache();
  }
  /** Allows the current tab's untrusted certificate for this session and reloads the target URL. */
  async proceedUnsafe(id=this.active):Promise<void>{
    const t=this.get(id);
    const cert=t.certError;
    if(!cert)return;
    const wc=t.view.webContents;
    this.certPolicy.allow(wc.session,cert.url,cert.fingerprint);
    t.certError=null;
    t.error='';
    t.insecure=true;
    await this.navigate(t.id,cert.url);
  }
  /** Navigates back to a safe page or resets the tab to the new-tab state when no history exists. */
  backToSafety(id=this.active):void{
    const t=this.get(id);
    const wc=t.view.webContents;
    if(wc.navigationHistory?.canGoBack?.()){
      t.certError=null;
      t.error='';
      wc.navigationHistory.goBack();
      return;
    }
    t.url='';
    t.title='新标签页';
    t.favicon='';
    t.error='';
    t.certError=null;
    t.insecure=false;
    this.layout();
    this.persist();
    this.emit();
  }
  action(action:string){const wc=this.get().view.webContents;if(action==='back'&&wc.navigationHistory.canGoBack())wc.navigationHistory.goBack();if(action==='forward'&&wc.navigationHistory.canGoForward())wc.navigationHistory.goForward();if(action==='reload')this.reload();if(action==='reload-clear-cache')void this.reloadClearCache();if(action==='stop')wc.stop();}
  close(id:string){const t=this.get(id);const wasActive=this.active===id;this.certPolicy.clearPending(t.view.webContents.id);this.closed(id);this.items.splice(this.items.indexOf(t),1);this.win.contentView.removeChildView(t.view);t.view.webContents.close();const visible=this.items.filter(item=>!item.hidden);if(wasActive){this.selectionChanged?.();this.active=visible[Math.max(0,visible.length-1)]?.id??'';}if(!visible.length)this.create();else if(!t.hidden||wasActive){this.layout();this.persist();this.emit();}}
  private closeMany(targets:Tab[],keepId:string){
    if(!targets.length)return;
    const closing=new Set(targets.map(t=>t.id));
    for(const t of targets){this.closed(t.id);this.win.contentView.removeChildView(t.view);t.view.webContents.close();}
    this.items=this.items.filter(t=>!closing.has(t.id));
    if(closing.has(this.active)){this.selectionChanged?.();this.active=keepId;}
    this.layout();this.persist();this.emit();
  }
  /** Closes all tabs except the specified tab. */
  closeOthers(id:string){const keep=this.get(id);this.closeMany(this.items.filter(t=>t.id!==keep.id),keep.id);}
  /** Closes all tabs to the right of the specified tab. */
  closeRight(id:string){const keep=this.get(id);const index=this.items.indexOf(keep);this.closeMany(this.items.slice(index+1),keep.id);}
  layout(){if(this.win.isDestroyed?.())return;const [w,h]=this.win.getContentSize();const sideW=this.effectiveSideWidth(w);const gap=this.side?SASH_WIDTH:0;for(const t of this.items){if(t.hidden){t.view.setBounds({x:0,y:88,width:Math.max(800,w-sideW-gap),height:Math.max(600,h-88)});t.view.setVisible(false);continue;}t.view.setBounds({x:0,y:88,width:Math.max(0,w-sideW-gap),height:Math.max(0,h-88)});t.view.setVisible(t.id===this.active&&!!t.url&&!isInternalUrl(t.url)&&!t.error);}}
  setFindOpen(open:boolean){
    this.findOpen=!!open;
    if(!this.findOpen){const tab=this.items.find(t=>t.id===this.active);if(tab&&!tab.view.webContents.isDestroyed())tab.view.webContents.stopFindInPage('clearSelection');}
    this.emit();
  }
  find(text:string,forward=true,findNext=false){
    const tab=this.items.find(t=>t.id===this.active);
    if(!tab||!tab.url||isInternalUrl(tab.url)||tab.view.webContents.isDestroyed())return;
    const query=text.trim();
    if(!query){tab.view.webContents.stopFindInPage('clearSelection');this.onFindEvent({type:'find-result',activeMatchOrdinal:0,matches:0});return;}
    tab.view.webContents.findInPage(query,{forward,findNext});
  }
  zoom(mode:'in'|'out'|'reset'){
    const tab=this.items.find(t=>t.id===this.active);
    if(!tab||!tab.url||isInternalUrl(tab.url)||tab.view.webContents.isDestroyed())return 1;
    const wc=tab.view.webContents;
    const current=wc.getZoomFactor?.()??1;
    const next=mode==='reset'?1:Math.min(2.5,Math.max(0.5,Math.round((current+(mode==='in'?0.1:-0.1))*100)/100));
    wc.setZoomFactor(next);
    this.win.webContents.send('app:event',{type:'zoom',factor:next});
    return next;
  }
  persist(){const visible=this.items.filter(t=>!t.hidden&&!t.transient);this.store.tabs={urls:visible.map(t=>t.url),items:visible.map(t=>({url:t.url,chatId:t.chatId??'',sideOpen:!!t.sideOpen})),active:visible.findIndex(t=>t.id===this.active)};void this.store.save().catch(error=>this.saveError(error));}
  /** Toggles DevTools for the visible webpage tab, falling back to the browser shell UI. */
  toggleDevTools(){
    const tab=this.items.find(t=>t.id===this.active);
    const hasVisiblePage=!!tab&&!!tab.url&&!isInternalUrl(tab.url)&&!tab.error;
    const target=hasVisiblePage?tab.view.webContents:this.win.webContents;
    if(target.isDestroyed())return;
    if(target.isDevToolsOpened())target.closeDevTools();
    else target.openDevTools({mode:'detach'});
  }
  shortcut(input:Electron.Input){
    if(input.type!=='keyDown')return false;
    const k=input.key.toLowerCase();
    if((k==='f12'&&!input.control&&!input.alt&&!input.meta)||(k==='i'&&input.control&&input.shift&&!input.alt&&!input.meta)){
      this.toggleDevTools();return true;
    }
    if(k==='f5'&&!input.control&&!input.alt&&!input.meta){
      if(input.shift)void this.reloadClearCache();else this.reload();
      return true;
    }
    if(!input.control)return false;
    if(k==='f'&&!input.shift&&!input.alt&&!input.meta){const active=this.items.find(t=>t.id===this.active);if(active?.url&&!isInternalUrl(active.url)){this.setFindOpen(true);this.onFindEvent({type:'find-open'});}return true;}
    if(k==='d'&&!input.shift&&!input.alt&&!input.meta){this.win.webContents.send('app:event',{type:'bookmark-toggle'});return true;}
    if(k==='h'&&!input.shift&&!input.alt&&!input.meta){this.openInternal('dv://history');return true;}
    if(k==='o'&&input.shift&&!input.alt&&!input.meta){this.openInternal('dv://bookmarks');return true;}
    if(k==='n'&&input.shift&&!input.alt&&!input.meta){this.onNewIncognito();return true;}
    if(k==='j'&&!input.shift&&!input.alt&&!input.meta){this.win.webContents.send('app:event',{type:'open-downloads'});return true;}
    if((k==='='||k==='+'||input.code==='NumpadAdd')&&!input.alt&&!input.meta){this.zoom('in');return true;}
    if((k==='-'||input.code==='NumpadSubtract')&&!input.alt&&!input.meta){this.zoom('out');return true;}
    if((k==='0'||input.code==='Numpad0')&&!input.alt&&!input.meta){this.zoom('reset');return true;}
    if(k==='r'&&!input.alt&&!input.meta){if(input.shift)void this.reloadClearCache();else this.reload();return true;}
    if(k==='t'){this.create();return true;}if(k==='w'){this.close(this.active);return true;}if(k==='l'){this.win.webContents.send('app:event',{type:'focus-address'});this.win.webContents.focus();return true;}if(k==='tab'){const visible=this.items.filter(t=>!t.researchReady);const i=visible.findIndex(t=>t.id===this.active);if(visible.length)this.select(visible[(i+(input.shift?-1:1)+visible.length)%visible.length].id);return true;}return false;
  }
  resetForProfile(){
    const old=[...this.items];
    this.items=[];
    this.active='';
    for(const t of old){
      this.closed(t.id);
      try{this.win.contentView.removeChildView(t.view);}catch{}
      try{if(!t.view.webContents.isDestroyed())t.view.webContents.close();}catch{}
    }
    const saved=this.store.tabs.items??[];
    if(saved.length){
      const ids=saved.map(item=>this.create(item.url,{chatId:item.chatId,sideOpen:item.sideOpen,activate:false}));
      const idx=Math.max(0,Math.min(ids.length-1,this.store.tabs.active??0));
      this.select(ids[idx]);
    }else{
      this.create();
    }
  }
  destroy(){for(const t of this.items)if(!t.view.webContents.isDestroyed())t.view.webContents.close();}
}
