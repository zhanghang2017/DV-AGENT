export const MAX_IMAGE_BYTES=20*1024*1024;
const supported=new Set(['image/png','image/jpeg','image/webp','image/gif']);
export function clipboardImages(clipboard){
  return [...(clipboard?.files??[])].filter(file=>supported.has(file.type)||/\.(png|jpe?g|webp|gif)$/i.test(file.name));
}
export function validateImageBatch(files,count){
  if(files.length+count>5)throw new Error('每条消息最多 5 张图片');
  if(files.some(file=>!file.size||file.size>MAX_IMAGE_BYTES))throw new Error('每张图片不能为空且不能超过 20 MiB');
}
async function base64(file){
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();reader.onload=()=>resolve(String(reader.result).split(',')[1]);reader.onerror=()=>reject(new Error('无法读取剪贴板图片'));reader.readAsDataURL(file);
  });
}
export function createChatImages({input,call,ensureChat,getChat,changed,error}){
  input.placeholder='输入消息，或粘贴图片…';input.title='Ctrl+V 粘贴图片，最多 5 张，每张不超过 20 MiB';
  const drafts=new Map(),cache=new Map();let pending=0,rendered='';
  const row=document.createElement('div');row.id='image-attachments';row.className='image-attachments';row.hidden=true;input.before(row);
  const dialog=document.createElement('dialog');dialog.className='image-preview';
  const close=document.createElement('button');close.type='button';close.textContent='关闭预览';close.onclick=()=>dialog.close();
  const large=document.createElement('img');large.alt='图片预览';dialog.append(close,large);document.body.append(dialog);
  dialog.addEventListener('click',event=>{if(event.target===dialog)dialog.close();});
  dialog.addEventListener('close',()=>large.removeAttribute('src'));
  const list=()=>drafts.get(getChat())??[];
  async function preview(meta,chatId){
    const key=chatId+':'+meta.id;
    if(!cache.has(key))cache.set(key,call('image.preview',{chatId,id:meta.id}).then(result=>result.url).catch(reason=>{cache.delete(key);throw reason;}));
    while(cache.size>128)cache.delete(cache.keys().next().value);
    return cache.get(key);
  }
  function thumbnail(meta,chatId,remove){
    const wrap=document.createElement('div');wrap.className='image-attachment';
    const button=document.createElement('button');button.type='button';button.title=`${meta.name} · ${meta.width} × ${meta.height} · 点击预览`;
    const img=document.createElement('img');img.alt=meta.name;button.append(img);wrap.append(button);
    void preview(meta,chatId).then(url=>{img.src=url;button.onclick=()=>{void call('image.preview',{chatId,id:meta.id,fullSize:true}).then(result=>{large.src=result.url;if(!dialog.open)dialog.showModal();}).catch(reason=>error(reason.message));};}).catch(reason=>{button.textContent='图片不可用';button.title=reason.message;});
    if(remove){const x=document.createElement('button');x.type='button';x.className='remove-image';x.textContent='×';x.title='移除图片';x.onclick=remove;wrap.append(x);}
    return wrap;
  }
  function render(){
    const signature=JSON.stringify([getChat(),list().map(meta=>meta.id),pending]);
    if(signature===rendered)return;rendered=signature;
    row.hidden=!list().length&&!pending;row.replaceChildren(...list().map(meta=>thumbnail(meta,getChat(),()=>{drafts.set(getChat(),list().filter(item=>item.id!==meta.id));render();changed();})));
    if(pending){const status=document.createElement('span');status.textContent='正在读取图片…';row.append(status);}
  }
  input.addEventListener('paste',event=>{
    const files=clipboardImages(event.clipboardData);
    if(!files.length)return;
    event.preventDefault();
    if(pending){error('请等待图片读取完成');return;}
    try{validateImageBatch(files,list().length);}catch(reason){error(reason.message);return;}
    const text=event.clipboardData.getData('text/plain');
    if(text){input.setRangeText(text,input.selectionStart,input.selectionEnd,'end');input.dispatchEvent(new Event('input',{bubbles:true}));}
    pending++;render();changed();
    void (async()=>{
      const chatId=await ensureChat();
      validateImageBatch(files,(drafts.get(chatId)??[]).length);
      for(const file of files){
        const meta=await call('image.stage',{chatId,data:await base64(file),name:file.name||'粘贴图片'});
        drafts.set(chatId,[...(drafts.get(chatId)??[]),meta]);
      }
    })().catch(reason=>error(reason.message)).finally(()=>{pending--;render();changed();});
  });
  return {
    render,busy:()=>pending>0,ids:()=>list().map(meta=>meta.id),
    consume(chatId,ids){drafts.set(chatId,(drafts.get(chatId)??[]).filter(meta=>!ids.includes(meta.id)));render();},
    renderMessage(node,attachments,chatId){
      const row=document.createElement('div');row.className='message-images';row.append(...attachments.map(meta=>thumbnail(meta,chatId)));node.append(row);
    }
  };
}
