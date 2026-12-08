import { BrowserWindow, WebContentsView } from 'electron';
import { randomUUID } from 'node:crypto';
import type { TabStore } from './tab-store.js';
import { searchURL } from './search-url.js';

export function address(value:string) {
  value=value.trim();if(!value)throw new Error('请输入网址或搜索词');
  if(!/^https?:\/\//i.test(value)){
    if(/^(localhost|\d+\.\d+\.\d+\.\d+)(:\d+)?([/?#]|$)/i.test(value))value='http://'+value;
    else if(/^[\w.-]+\.[a-z]{2,}(:\d+)?([/?#]|$)/i.test(value))value='https://'+value;
    else if(/^[a-zA-Z][\w+.-]*:/.test(value))throw new Error('仅支持 HTTP(S) 网页');
    else value=searchURL(value);
  }
  const url=new URL(value);if(!['http:','https:'].includes(url.protocol)||url.username||url.password)throw new Error('仅支持 HTTP(S) 网页');return url.href;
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

export interface Tab {id:string;view:WebContentsView;title:string;url:string;favicon:string;revision:number;error:string}
export class Tabs {
  items:Tab[]=[];active='';side=false;settings=false;
  private faviconCache=new Map<string,string>();
  constructor(private win:BrowserWindow,private store:TabStore,private emit:()=>void,private closed:(id:string)=>void,private saveError:(error:Error)=>void=()=>{},private onViewCreated:()=>void=()=>{},private onViewFocus:()=>void=()=>{}){}
  state(){return this.items.map(t=>({id:t.id,title:t.title,url:t.url,favicon:t.favicon,error:t.error,loading:t.view.webContents.isLoading(),back:t.view.webContents.navigationHistory.canGoBack(),forward:t.view.webContents.navigationHistory.canGoForward()}));}
  get(id=this.active){const t=this.items.find(t=>t.id===id);if(!t)throw new Error('目标标签已关闭');return t;}
  create(url='',options?:{afterId?:string}) {
    const view=new WebContentsView({webPreferences:{partition:'persist:browser',contextIsolation:true,nodeIntegration:false,sandbox:true}});
    const t:Tab={id:randomUUID(),view,title:'新标签页',url:'',favicon:'',revision:0,error:''};
    const afterIndex=options?.afterId?this.items.findIndex(item=>item.id===options.afterId):-1;
    if(afterIndex>=0)this.items.splice(afterIndex+1,0,t);else this.items.push(t);
    this.win.contentView.addChildView(view);view.setBackgroundColor('#ffffff');this.onViewCreated();
    const wc=view.webContents;
    wc.on('focus',()=>this.onViewFocus());
    wc.on('page-title-updated',(_e,title)=>{t.title=title;this.emit();});
    wc.on('did-start-navigation',(_e,navUrl,_inPlace,main)=>{
      if(!main)return;
      t.revision++;t.error='';
      try{if(!t.url||new URL(navUrl).origin!==new URL(t.url).origin)t.favicon='';}catch{t.favicon='';}
      this.emit();
    });
    wc.on('page-favicon-updated',(_e,favicons)=>{
      if(!Array.isArray(favicons)||!favicons.length)return;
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
    const update=()=>{t.url=wc.getURL();t.title=wc.getTitle()||t.url||'新标签页';this.persist();this.emit();};
    wc.on('did-navigate',update);wc.on('did-navigate-in-page',update);wc.on('did-stop-loading',update);
    wc.on('did-start-loading',()=>this.emit());
    wc.on('did-fail-load',(_e,code,description,_url,main)=>{if(main&&code!==-3){t.error=`页面加载失败 (${code}) ${description}`;this.emit();}});
    wc.on('render-process-gone',()=>{t.error='页面进程已退出，请刷新';t.revision++;this.emit();});
    wc.on('will-navigate',(event,href)=>{try{address(href);}catch{event.preventDefault();}});
    wc.on('will-redirect',(event,href)=>{try{address(href);}catch{event.preventDefault();}});
    wc.setWindowOpenHandler(({url})=>{try{const href=address(url);setImmediate(()=>this.create(href));}catch{}return {action:'deny'};});
    wc.on('before-input-event',(event,input)=>{if(this.shortcut(input)){event.preventDefault();}});
    this.select(t.id);if(url)void this.navigate(t.id,url).catch(()=>{});return t.id;
  }
  selectionChanged?:()=>void;
  select(id:string){this.get(id);if(this.active!==id)this.selectionChanged?.();this.active=id;this.settings=false;this.layout();this.persist();this.emit();}
  async navigate(id:string,value:string){const t=this.get(id);const href=address(value);t.url=href;t.error='';this.layout();this.emit();try{await t.view.webContents.loadURL(href);}catch(error:any){if(error.code!=='ERR_ABORTED'){t.error='页面加载失败，请检查地址及网络';this.emit();throw new Error(t.error);}}}
  /** Duplicates a tab immediately to its right. */
  duplicate(id:string){const t=this.get(id);return this.create(t.url,{afterId:t.id});}
  /** Reloads a specific tab normally when it has an active URL. */
  reload(id=this.active){const t=this.get(id);if(t.url)t.view.webContents.reload();}
  /** Clears browser session HTTP cache and reloads the tab ignoring cache. */
  async reloadClearCache(id=this.active){
    const t=this.get(id);
    if(!t.url)return;
    const wc=t.view.webContents;
    await wc.session.clearCache();
    if(!wc.isDestroyed())wc.reloadIgnoringCache();
  }
  action(action:string){const wc=this.get().view.webContents;if(action==='back'&&wc.navigationHistory.canGoBack())wc.navigationHistory.goBack();if(action==='forward'&&wc.navigationHistory.canGoForward())wc.navigationHistory.goForward();if(action==='reload')this.reload();if(action==='reload-clear-cache')void this.reloadClearCache();if(action==='stop')wc.stop();}
  close(id:string){const t=this.get(id);this.closed(id);this.items.splice(this.items.indexOf(t),1);this.win.contentView.removeChildView(t.view);t.view.webContents.close();if(this.active===id)this.active=this.items[Math.max(0,this.items.length-1)]?.id??'';if(!this.items.length)this.create();else{this.layout();this.persist();this.emit();}}
  private closeMany(targets:Tab[],keepId:string){
    if(!targets.length)return;
    const closing=new Set(targets.map(t=>t.id));
    for(const t of targets){this.closed(t.id);this.win.contentView.removeChildView(t.view);t.view.webContents.close();}
    this.items=this.items.filter(t=>!closing.has(t.id));
    if(closing.has(this.active))this.active=keepId;
    this.layout();this.persist();this.emit();
  }
  /** Closes all tabs except the specified tab. */
  closeOthers(id:string){const keep=this.get(id);this.closeMany(this.items.filter(t=>t.id!==keep.id),keep.id);}
  /** Closes all tabs to the right of the specified tab. */
  closeRight(id:string){const keep=this.get(id);const index=this.items.indexOf(keep);this.closeMany(this.items.slice(index+1),keep.id);}
  layout(){if(this.win.isDestroyed?.())return;const [w,h]=this.win.getContentSize();for(const t of this.items){t.view.setBounds({x:0,y:88,width:Math.max(0,w-(this.side&&!this.settings?400:0)),height:Math.max(0,h-88)});t.view.setVisible(t.id===this.active&&!!t.url&&!this.settings&&!t.error);}}
  persist(){this.store.tabs={urls:this.items.map(t=>t.url),active:this.items.findIndex(t=>t.id===this.active)};void this.store.save().catch(error=>this.saveError(error));}
  /** Toggles DevTools for the visible webpage tab, falling back to the browser shell UI. */
  toggleDevTools(){
    const tab=this.items.find(t=>t.id===this.active);
    const hasVisiblePage=!!tab&&!!tab.url&&!this.settings&&!tab.error;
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
    if(k==='r'&&!input.alt&&!input.meta){if(input.shift)void this.reloadClearCache();else this.reload();return true;}
    if(k==='t'){this.create();return true;}if(k==='w'){this.close(this.active);return true;}if(k==='l'){this.win.webContents.send('app:event',{type:'focus-address'});this.win.webContents.focus();return true;}if(k==='tab'){const i=this.items.findIndex(t=>t.id===this.active);this.select(this.items[(i+(input.shift?-1:1)+this.items.length)%this.items.length].id);return true;}return false;
  }
  destroy(){for(const t of this.items)if(!t.view.webContents.isDestroyed())t.view.webContents.close();}
}
