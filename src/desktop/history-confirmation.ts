import {WebContentsView,type BrowserWindow,type WebContents} from 'electron';

type PendingConfirmation={id:number;resolve:(confirmed:boolean)=>void;opening:ReturnType<typeof setTimeout>};

export class HistoryConfirmation {
  readonly view:WebContentsView;
  private ready?:Promise<void>;
  private pending?:PendingConfirmation;
  private nextId=0;

  constructor(private readonly owner:BrowserWindow,preload:string,private readonly page:string){
    this.view=new WebContentsView({webPreferences:{preload,contextIsolation:true,nodeIntegration:false,sandbox:true}});
    this.view.setBackgroundColor('#00000000');
    this.view.setVisible(false);
    this.view.webContents.setWindowOpenHandler(()=>({action:'deny'}));
    this.view.webContents.on('will-navigate',event=>event.preventDefault());
    this.view.webContents.on('before-input-event',(event,input)=>{
      if(input.type==='keyDown'&&input.key==='Escape'&&this.pending){
        event.preventDefault();
        this.cancel();
      }
    });
    this.view.webContents.on('render-process-gone',()=>{this.ready=undefined;this.cancel();});
    owner.webContents.on('did-start-loading',()=>this.cancel());
    owner.webContents.on('render-process-gone',()=>this.cancel());
    owner.on('resize',()=>this.position());
    owner.on('focus',()=>this.keepFocus());
    owner.on('closed',()=>{
      this.cancel();
      if(!this.view.webContents.isDestroyed())this.view.webContents.close();
    });
  }

  handleInvoke(sender:WebContents,frame:Electron.WebFrameMain|null,method:string,args:unknown){
    if(sender!==this.view.webContents||frame!==sender.mainFrame)throw new Error('Untrusted caller');
    if(!args||typeof args!=='object'||Array.isArray(args))throw new Error('无效参数');
    const {id,confirmed}=args as Record<string,unknown>;
    if(method==='history.confirm.ready')this.show(id);
    else if(method==='history.confirm.respond')this.respond(id,confirmed);
    else throw new Error('Untrusted caller');
  }

  get open(){return Boolean(this.pending);}

  private position(){
    if(!this.pending||this.owner.isDestroyed())return;
    const [width,height]=this.owner.getContentSize();
    this.view.setBounds({x:0,y:0,width,height});
  }

  raise(){
    if(this.view.getVisible()&&!this.owner.isDestroyed())this.owner.contentView.addChildView(this.view);
  }

  keepFocus(){
    if(this.view.getVisible()&&!this.owner.isDestroyed()&&this.owner.isFocused()&&!this.view.webContents.isFocused()){
      this.view.webContents.focus();
    }
  }

  async ask(args:{title?:unknown;detail?:unknown}):Promise<boolean>{
    if(this.pending||this.owner.isDestroyed()||this.view.webContents.isDestroyed())return false;
    const {title,detail}=args;
    if(typeof title!=='string'||!title||title.length>120||typeof detail!=='string'||!detail||detail.length>400)return false;
    const id=++this.nextId;
    return new Promise(resolve=>{
      this.pending={id,resolve,opening:setTimeout(()=>{if(this.pending?.id===id)this.cancel();},10000)};
      this.ready??=this.view.webContents.loadFile(this.page);
      void this.ready.then(()=>{
        if(this.pending?.id!==id||this.owner.isDestroyed())return;
        this.view.webContents.send('app:event',{type:'history-confirmation',id,title,detail});
      }).catch(()=>{
        this.ready=undefined;
        if(this.pending?.id===id)this.cancel();
      });
    });
  }

  private show(id:unknown){
    if(!this.pending||this.pending.id!==id||this.owner.isDestroyed()||this.view.getVisible())return;
    clearTimeout(this.pending.opening);
    this.position();
    this.view.setVisible(true);
    this.raise();
    this.view.webContents.focus();
  }

  private respond(id:unknown,confirmed:unknown){
    if(!this.pending||this.pending.id!==id||typeof confirmed!=='boolean'||!this.view.getVisible())return;
    this.finish(confirmed);
  }

  cancel(){this.finish(false);}

  private finish(confirmed:boolean){
    const request=this.pending;
    if(!request)return;
    this.pending=undefined;
    clearTimeout(request.opening);
    if(!this.owner.isDestroyed()){
      this.view.setVisible(false);
      if(!this.owner.webContents.isDestroyed())this.owner.webContents.focus();
    }
    request.resolve(confirmed);
  }
}
