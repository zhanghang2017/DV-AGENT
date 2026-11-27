// Headless administration uses the same desktop repository and credential service as the app.
const {app,safeStorage}=require('electron');
const path=require('node:path');
const fs=require('node:fs/promises');
const root=path.resolve(__dirname,'..');
const directory=path.resolve(process.env.DV_AGENT_DATA_DIR||path.join(root,'data'));
app.setPath('userData',directory);app.setPath('sessionData',directory);
let backend,repository;
if(!app.requestSingleInstanceLock())app.exit(1);
app.whenReady().then(async()=>{
  const {BackendBridge}=require('../dist/desktop/backend.js');
  const {Repository}=require('../dist/desktop/repository.js');
  const {DesktopApplication}=require('../dist/desktop/application.js');
  repository=new Repository(directory,{
    encrypt:async value=>(await safeStorage.encryptStringAsync(value)).toString('base64'),
    decrypt:async value=>(await safeStorage.decryptStringAsync(Buffer.from(value,'base64'))).result
  });await repository.load();
  const transport=new BackendBridge({root,profile:directory,packaged:false,resources:'',tools:[],config:()=>repository.runtimeConfig(),restoreMcp:false,event:()=>{},changed:()=>{},host:async(method,args)=>{
    if(method.startsWith('credential.'))return backend.host(method,args);
    throw new Error('No browser capabilities in administration mode');
  }});
  backend=new DesktopApplication(repository,transport,()=>{},()=>{});
  await backend.start();
  const state=await backend.request('state');
  const models=state.settings.models;
  const selected=models.find(model=>model.id===state.settings.selectedModel);
  if(selected?.hasKey){
    const key=await repository.secret('model',selected.id);
    if(!key)throw new Error();
    if(process.argv.includes('--scan')){
      const scan=async file=>{const info=await fs.stat(file);if(info.isDirectory()){for(const name of await fs.readdir(file))await scan(path.join(file,name));}else if((await fs.readFile(file)).includes(Buffer.from(key)))throw new Error('Plaintext credential found');};
      for(const name of ['src','scripts','tests','docs','packages/ai/dv_agent','README.md','package.json','package-lock.json','release/win-unpacked/resources/app.asar','release/DV-AGENT Setup '+require('../package.json').version+'.exe'])await scan(path.join(root,name));
      for(const name of await fs.readdir(directory))if(/^dv-agent\.sqlite(?:-wal|-shm)?$/.test(name))await scan(path.join(directory,name));
      console.log('Credential scan passed: no plaintext key in source, configuration or packaged artifacts.');
    }
  }
  console.log('Python backend ready; models: '+models.length+'; chats preserved: '+(await repository.listChats()).items.length+'; saved default key decrypted.');
  if(process.argv.includes('--connect')&&selected)await backend.request('model.test',{id:selected.id});
  await backend.stop();await repository.close();app.quit();
}).catch(async()=>{console.error('Local backend verification failed; credentials omitted.');await backend?.stop();await repository?.close().catch(()=>{});app.exit(1);});
