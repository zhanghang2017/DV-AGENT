const api=window.agentBrowser;
const zoomVal=document.getElementById('menu-zoom-val');

document.getElementById('browser-menu').addEventListener('click',async e=>{
  const zoomBtn=e.target.closest('[data-zoom]');
  if(zoomBtn){
    await api.invoke('tab.zoom',{mode:zoomBtn.dataset.zoom});
    return;
  }
  const btn=e.target.closest('[data-action]');
  if(!btn)return;
  const act=btn.dataset.action;
  if(act==='new-tab'){await api.invoke('browser.menu',{open:false});await api.invoke('tab.new');}
  else if(act==='new-incognito-window'){await api.invoke('browser.menu',{open:false});await api.invoke('window.newIncognito');}
  else if(act==='history'){await api.invoke('settings',{open:true,section:'history'});}
  else if(act==='bookmarks'){await api.invoke('settings',{open:true,section:'bookmarks'});}
  else if(act==='passwords'){await api.invoke('settings',{open:true,section:'passwords'});}
  else if(act==='downloads'){await api.invoke('browser.menu',{open:false});await api.invoke('downloads.toggle',{open:true});}
  else if(act==='find'){await api.invoke('browser.menu',{open:false});await api.invoke('find.open',{open:true});}
  else if(act==='devtools'){await api.invoke('devtools.toggle');}
  else if(act.startsWith('settings-')){await api.invoke('settings',{open:true,section:act.slice(9)});}
});

window.addEventListener('keydown',e=>{
  if(e.key==='Escape'){e.preventDefault();void api.invoke('browser.menu',{open:false});}
});
window.addEventListener('blur',()=>{void api.invoke('browser.menu',{open:false});});

api.onEvent(event=>{
  if(event.type==='menu-data'){
    zoomVal.textContent=`${event.zoom||100}%`;
    if(typeof event.hasPage==='boolean'){
      const disabled=!event.hasPage;
      for(const el of document.querySelectorAll('[data-action="find"],[data-zoom]'))el.disabled=disabled;
    }
  }
});
