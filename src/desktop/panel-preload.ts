import { contextBridge, ipcRenderer } from 'electron';
contextBridge.exposeInMainWorld('agentBrowser',{
  invoke:(method:string,args:unknown={})=>ipcRenderer.invoke('app:invoke',method,args),
  onEvent:(callback:(event:unknown)=>void)=>{const listener=(_e:Electron.IpcRendererEvent,event:unknown)=>callback(event);ipcRenderer.on('app:event',listener);return ()=>ipcRenderer.removeListener('app:event',listener);}
});
