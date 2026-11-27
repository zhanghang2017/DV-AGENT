import { BrowserWindow, WebContentsView } from 'electron';
import { randomUUID } from 'node:crypto';
import type { TabStore } from './tab-store.js';

export function address(value:string) {
  value=value.trim();if(!value)throw new Error('请输入网址或搜索词');
  if(!/^https?:\/\//i.test(value)){
    if(/^(localhost|\d+\.\d+\.\d+\.\d+)(:\d+)?([/?#]|$)/i.test(value))value='http://'+value;
    else if(/^[\w.-]+\.[a-z]{2,}(:\d+)?([/?#]|$)/i.test(value))value='https://'+value;
    else if(/^[a-zA-Z][\w+.-]*:/.test(value))throw new Error('仅支持 HTTP(S) 网页');
    else value='https://www.bing.com/search?q='+encodeURIComponent(value);
  }
  const url=new URL(value);if(!['http:','https:'].includes(url.protocol)||url.username||url.password)throw new Error('仅支持 HTTP(S) 网页');return url.href;
}
export interface Tab {id:string;view:WebContentsView;title:string;url:string;revision:number;error:string}
export class Tabs {
  items:Tab[]=[];active='';side=false;settings=false;
  constructor(private win:BrowserWindow,private store:TabStore,private emit:()=>void,private closed:(id:string)=>void,private saveError:(error:Error)=>void=()=>{}){}
  state(){return this.items.map(t=>({id:t.id,title:t.title,url:t.url,error:t.error,loading:t.view.webContents.isLoading(),back:t.view.webContents.navigationHistory.canGoBack(),forward:t.view.webContents.navigationHistory.canGoForward()}));}
  get(id=this.active){const t=this.items.find(t=>t.id===id);if(!t)throw new Error('目标标签已关闭');return t;}
  create(url='') {
    const view=new WebContentsView({webPreferences:{partition:'persist:browser',contextIsolation:true,nodeIntegration:false,sandbox:true}});
    const t:Tab={id:randomUUID(),view,title:'新标签页',url:'',revision:0,error:''};
    this.items.push(t);this.win.contentView.addChildView(view);view.setBackgroundColor('#ffffff');
    const wc=view.webContents;
    wc.on('page-title-updated',(_e,title)=>{t.title=title;this.emit();});
    wc.on('did-start-navigation',(_e,_url,_inPlace,main)=>{if(main){t.revision++;t.error='';this.emit();}});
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
  select(id:string){this.get(id);this.active=id;this.settings=false;this.layout();this.persist();this.emit();}
  async navigate(id:string,value:string){const t=this.get(id);const href=address(value);t.url=href;t.error='';this.layout();this.emit();try{await t.view.webContents.loadURL(href);}catch(error:any){if(error.code!=='ERR_ABORTED'){t.error='页面加载失败，请检查地址及网络';this.emit();throw new Error(t.error);}}}
  action(action:string){const wc=this.get().view.webContents;if(action==='back'&&wc.navigationHistory.canGoBack())wc.navigationHistory.goBack();if(action==='forward'&&wc.navigationHistory.canGoForward())wc.navigationHistory.goForward();if(action==='reload')wc.reload();if(action==='stop')wc.stop();}
  close(id:string){const t=this.get(id);this.closed(id);this.items.splice(this.items.indexOf(t),1);this.win.contentView.removeChildView(t.view);t.view.webContents.close();if(this.active===id)this.active=this.items[Math.max(0,this.items.length-1)]?.id??'';if(!this.items.length)this.create();else{this.layout();this.persist();this.emit();}}
  layout(){const [w,h]=this.win.getContentSize();for(const t of this.items){t.view.setBounds({x:0,y:88,width:Math.max(0,w-(this.side?400:0)),height:Math.max(0,h-88)});t.view.setVisible(t.id===this.active&&!!t.url&&!this.settings&&!t.error);}}
  persist(){this.store.tabs={urls:this.items.map(t=>t.url),active:this.items.findIndex(t=>t.id===this.active)};void this.store.save().catch(error=>this.saveError(error));}
  shortcut(input:Electron.Input){if(input.type!=='keyDown'||!input.control)return false;const k=input.key.toLowerCase();if(k==='t'){this.create();return true;}if(k==='w'){this.close(this.active);return true;}if(k==='l'){this.win.webContents.send('app:event',{type:'focus-address'});this.win.webContents.focus();return true;}if(k==='tab'){const i=this.items.findIndex(t=>t.id===this.active);this.select(this.items[(i+(input.shift?-1:1)+this.items.length)%this.items.length].id);return true;}return false;}
  destroy(){for(const t of this.items)if(!t.view.webContents.isDestroyed())t.view.webContents.close();}
}
