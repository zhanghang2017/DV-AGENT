import type {Repository} from './repository.js';
export class TabStore {
  tabs:{urls:string[];active:number}={urls:[],active:0};
  private queue:Promise<unknown>=Promise.resolve();
  constructor(private repository:Repository){}
  async load(){this.tabs=await this.repository.call('tabs');}
  save(){const value=structuredClone(this.tabs);const operation=this.queue.catch(()=>{}).then(()=>this.repository.call('saveTabs',value));this.queue=operation;return operation;}
}
