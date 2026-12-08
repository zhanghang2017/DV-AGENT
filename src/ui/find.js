import {mountIcons} from './icons.js';

mountIcons();
const api=window.agentBrowser;
const input=document.getElementById('find-input');
const count=document.getElementById('find-count');

input.oninput=()=>void api.invoke('find.query',{text:input.value,forward:true,findNext:false});
input.onkeydown=e=>{
  if(e.key==='Enter'){e.preventDefault();void api.invoke('find.query',{text:input.value,forward:!e.shiftKey,findNext:true});}
  else if(e.key==='Escape'){e.preventDefault();void api.invoke('find.open',{open:false});}
};
document.getElementById('find-prev').onclick=()=>void api.invoke('find.query',{text:input.value,forward:false,findNext:true});
document.getElementById('find-next').onclick=()=>void api.invoke('find.query',{text:input.value,forward:true,findNext:true});
document.getElementById('find-close').onclick=()=>void api.invoke('find.open',{open:false});

api.onEvent(event=>{
  if(event.type==='find-focus'){input.focus();input.select();}
  else if(event.type==='find-result'){count.textContent=`${event.activeMatchOrdinal||0}/${event.matches||0}`;}
});
