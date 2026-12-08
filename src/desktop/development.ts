import {app,type BrowserWindow,type WebContentsView} from 'electron';
import type {Tabs} from './tabs.js';

interface Update {sequence:number;desktop?:boolean;ui?:boolean;python?:boolean}
interface ViewState {draft?:string;modelId?:string;side?:boolean;settings?:boolean;bounds?:Electron.Rectangle;maximized?:boolean}

// This channel exists only for an unpackaged app launched by scripts/dev.mjs.
export async function attachDevelopment(options:{win:BrowserWindow;tabs:Tabs;overlays?:WebContentsView[];busy:()=>boolean;restartBackend:()=>Promise<void>}){
  const {win,tabs}=options;
  const send=(message:object)=>{if(process.connected)process.send?.(message);};
  let view:ViewState|undefined,pending:Update|undefined,applying=false,closed=false,timer:NodeJS.Timeout|undefined;
  let rendererLoaded:(()=>void)|undefined;
  let initialize!:(value:ViewState|undefined)=>void;
  const initialized=new Promise<ViewState|undefined>(resolve=>{initialize=resolve;});
  const capture=async():Promise<ViewState>=>{
    let timeout:NodeJS.Timeout|undefined;
    try{
      const draft=await Promise.race([
        win.webContents.executeJavaScript("({draft:document.getElementById('prompt')?.value??'',modelId:document.getElementById('chat-model')?.dataset.modelId??''})"),
        new Promise<never>((_resolve,reject)=>{timeout=setTimeout(()=>reject(new Error('读取开发界面状态超时')),10000);})
      ]);
      return {...draft,side:tabs.side,settings:tabs.settings,bounds:win.getNormalBounds(),maximized:win.isMaximized()};
    }finally{clearTimeout(timeout);}
  };
  const apply=async()=>{
    if(closed||applying||!pending)return;
    if(options.busy()){
      send({type:'dev:waiting',sequence:pending.sequence});
      timer=setTimeout(()=>{void apply();},250);return;
    }
    applying=true;const update=pending;pending=undefined;
    try{
      if(update.desktop){
        view=await capture();send({type:'dev:restarting',sequence:update.sequence,view});app.quit();return;
      }
      if(update.python)await options.restartBackend();
      if(update.ui){
        view=await capture();
        await new Promise<void>((resolve,reject)=>{
          const timeout=setTimeout(()=>{rendererLoaded=undefined;reject(new Error('界面刷新超时'));},15000);
          rendererLoaded=()=>{clearTimeout(timeout);rendererLoaded=undefined;resolve();};
          for(const overlay of options.overlays??[])if(!overlay.webContents.isDestroyed())overlay.webContents.reloadIgnoringCache();
          win.webContents.reloadIgnoringCache();
        });
      }
      send({type:'dev:applied',sequence:update.sequence});
    }catch(error){send({type:'dev:applied',sequence:update.sequence,error:String(error)});}
    finally{applying=false;if(pending&&!closed)timer=setTimeout(()=>{void apply();},0);}
  };
  const message=(value:any)=>{
    if(!value||typeof value!=='object')return;
    if(value.type==='dev:initialize'){initialize(value.view);return;}
    if(value.type==='dev:quit'){closed=true;clearTimeout(timer);app.quit();return;}
    if(value.type!=='dev:update'||!Number.isSafeInteger(value.sequence))return;
    pending={sequence:value.sequence,desktop:pending?.desktop||!!value.desktop,ui:pending?.ui||!!value.ui,python:pending?.python||!!value.python};
    clearTimeout(timer);void apply();
  };
  process.on('message',message);
  process.once('disconnect',()=>{closed=true;clearTimeout(timer);app.quit();});
  app.once('before-quit',()=>{closed=true;clearTimeout(timer);process.off('message',message);});
  send({type:'dev:boot'});
  const timeout=setTimeout(()=>initialize(undefined),5000);
  view=await initialized;clearTimeout(timeout);
  if(view){
    if(view.bounds)win.setBounds(view.bounds);
    if(view.maximized)win.maximize();
    tabs.side=!!view.side;tabs.settings=!!view.settings;tabs.layout();
  }
  return {
    get updating(){return applying;},
    restore:()=>{const restore=view;view=undefined;return restore??null;},
    rendererReady:()=>{rendererLoaded?.();return true;},
    ready:()=>send({type:'dev:ready'})
  };
}
