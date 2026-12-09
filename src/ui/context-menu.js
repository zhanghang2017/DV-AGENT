import {icon} from './icons.js';

const api=window.agentBrowser;
const menu=document.getElementById('context-menu');
let activeIndex=-1;

function itemsList(){
  return [...menu.querySelectorAll('button[role="menuitem"]:not(:disabled)')];
}

function setActive(index){
  const items=itemsList();
  for(const el of menu.querySelectorAll('button[role="menuitem"]'))el.classList.remove('focused');
  if(!items.length){activeIndex=-1;return;}
  activeIndex=((index%items.length)+items.length)%items.length;
  items[activeIndex].classList.add('focused');
  items[activeIndex].focus({preventScroll:true});
}

function renderItems(items){
  activeIndex=-1;
  menu.replaceChildren();
  for(const item of items){
    if(item.type==='separator'){
      const sep=document.createElement('div');
      sep.className='context-menu-sep';
      sep.setAttribute('role','separator');
      menu.append(sep);
      continue;
    }
    const btn=document.createElement('button');
    btn.type='button';
    btn.className=`context-menu-item${item.accent?' ai-accent':''}`;
    btn.setAttribute('role','menuitem');
    btn.dataset.action=item.id;
    btn.disabled=item.enabled===false;
    const iconSpan=document.createElement('span');
    iconSpan.className='context-menu-icon';
    if(item.icon)iconSpan.innerHTML=icon(item.icon);
    const labelSpan=document.createElement('span');
    labelSpan.className='context-menu-label';
    labelSpan.textContent=item.label??'';
    btn.append(iconSpan,labelSpan);
    if(item.shortcut){
      const kbd=document.createElement('span');
      kbd.className='context-menu-shortcut';
      kbd.textContent=item.shortcut;
      btn.append(kbd);
    }
    menu.append(btn);
  }
}

menu.addEventListener('click',e=>{
  const btn=e.target.closest('button[data-action]');
  if(!btn||btn.disabled)return;
  void api.invoke('context.action',{id:btn.dataset.action});
});

menu.addEventListener('mousemove',e=>{
  const btn=e.target.closest('button[role="menuitem"]:not(:disabled)');
  if(!btn)return;
  const items=itemsList();
  const idx=items.indexOf(btn);
  if(idx>=0&&idx!==activeIndex)setActive(idx);
});

window.addEventListener('keydown',e=>{
  if(e.key==='Escape'){e.preventDefault();void api.invoke('context.close');return;}
  if(e.key==='ArrowDown'){e.preventDefault();setActive(activeIndex<0?0:activeIndex+1);return;}
  if(e.key==='ArrowUp'){e.preventDefault();setActive(activeIndex<0?itemsList().length-1:activeIndex-1);return;}
  if(e.key==='Enter'){
    const items=itemsList();
    if(activeIndex>=0&&items[activeIndex]){e.preventDefault();items[activeIndex].click();}
  }
});

window.addEventListener('blur',()=>{void api.invoke('context.close');});

api.onEvent(event=>{
  if(event.type==='context-menu-data'&&Array.isArray(event.items)){
    renderItems(event.items);
  }
});
