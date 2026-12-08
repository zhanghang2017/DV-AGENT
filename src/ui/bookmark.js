import {escapeHTML as esc} from './html.js';
import {mountIcons} from './icons.js';
import {bindDropdown} from './dropdown.js';

mountIcons();
const api=window.agentBrowser;
const heading=document.getElementById('bookmark-heading');
const titleInput=document.getElementById('bookmark-title');
const folderInput=document.getElementById('bookmark-folder');
const folderMenu=document.getElementById('bookmark-folder-menu');
const folderPicker=bindDropdown(document.getElementById('bookmark-folder-trigger'),folderMenu,option=>{folderInput.value=option.dataset.value;});
const newFolderRow=document.getElementById('bookmark-new-folder-row');
const newFolderInput=document.getElementById('bookmark-new-folder-name');
let currentUrl='';
let folderList=[];

function renderFolders(selectedId){
  const byParent=new Map();
  for(const f of folderList){
    const key=f.parentId||'';
    if(!byParent.has(key))byParent.set(key,[]);
    byParent.get(key).push(f);
  }
  const options=[];
  function walk(parentId,depth){
    for(const f of byParent.get(parentId)||[]){
      const prefix=depth>0?'\u3000'.repeat(depth)+'└ ':'';
      options.push(`<button type="button" role="menuitemradio" aria-checked="false" tabindex="-1" data-value="${esc(f.id)}"><span class="source-label">${prefix}${esc(f.name)}</span><span class="source-check"></span></button>`);
      walk(f.id,depth+1);
    }
  }
  walk('',0);
  folderMenu.innerHTML=options.join('');
  const target=selectedId||'bar';
  folderInput.value=target;
  folderPicker.setValue(target);
}

document.getElementById('bookmark-new-folder-btn').onclick=()=>{
  newFolderRow.hidden=!newFolderRow.hidden;
  if(!newFolderRow.hidden){newFolderInput.value='';newFolderInput.focus();}
};
const saveFolderBtn=document.getElementById('bookmark-new-folder-save');
saveFolderBtn.onclick=async()=>{
  const name=newFolderInput.value.trim();
  if(!name||saveFolderBtn.disabled)return;
  saveFolderBtn.disabled=true;
  try{
    const created=await api.invoke('bookmark.folder.create',{name,parentId:folderInput.value||'bar'});
    folderList.push({...created,createdAt:Date.now()});
    renderFolders(created.id);
    newFolderRow.hidden=true;
  }catch{}finally{saveFolderBtn.disabled=false;}
};
newFolderInput.onkeydown=e=>{
  if(e.key==='Enter'){e.preventDefault();document.getElementById('bookmark-new-folder-save').click();}
};

document.getElementById('bookmark-form').onsubmit=async e=>{
  e.preventDefault();
  if(!currentUrl)return;
  await api.invoke('bookmark.save',{url:currentUrl,title:titleInput.value,folderId:folderInput.value||'bar'});
  await api.invoke('bookmark.popover',{open:false});
};
document.getElementById('bookmark-remove').onclick=async()=>{
  if(currentUrl)await api.invoke('bookmark.toggle',{url:currentUrl});
  await api.invoke('bookmark.popover',{open:false});
};
window.addEventListener('keydown',e=>{
  if(e.key==='Escape'||((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='d')){e.preventDefault();void api.invoke('bookmark.popover',{open:false});}
});
window.addEventListener('blur',()=>{void api.invoke('bookmark.popover',{open:false});});

api.onEvent(event=>{
  if(event.type==='bookmark-data'){
    currentUrl=event.url||'';
    folderList=Array.isArray(event.folders)?[...event.folders]:[];
    heading.textContent=event.isNew?'已添加书签':'修改书签';
    titleInput.value=event.title||event.url||'';
    newFolderRow.hidden=true;
    folderPicker.close();
    renderFolders(event.folderId||'bar');
    titleInput.focus();
    titleInput.select();
  }
});
