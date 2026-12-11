import type {Repository} from './repository.js';
export interface SavedTabItem { url: string; chatId?: string; sideOpen?: boolean }
export class TabStore {
  tabs:{urls:string[];items?:SavedTabItem[];active:number}={urls:[],items:[],active:0};
  profileId='';
  incognito=false;
  private queue:Promise<unknown>=Promise.resolve();
  constructor(private repository:Repository){}
  async load(profileId=this.profileId){
    this.profileId=profileId;
    if(this.incognito){this.tabs={urls:[],items:[],active:0};return;}
    const data=await this.repository.call('tabItems',{profileId:this.profileId});
    const items:SavedTabItem[]=Array.isArray(data?.items)?data.items:(data?.urls??[]).map((url:string)=>({url,chatId:'',sideOpen:false}));
    this.tabs={urls:items.map(i=>i.url),items,active:data?.active??0};
  }
  save(){
    if(this.incognito)return Promise.resolve();
    const value={...structuredClone(this.tabs),profileId:this.profileId};
    const operation=this.queue.catch(()=>{}).then(()=>this.repository.call('saveTabs',value));
    this.queue=operation;return operation;
  }
}
