import {escapeHTML as esc} from './html.js';
import {icon} from './icons.js';

const api=window.agentBrowser;
const menu=document.getElementById('omnibox-menu');
let items=[];
let activeIndex=-1;

function badgeText(kind){
  if(kind==='navigate')return '前往';
  if(kind==='search-direct'||kind==='search')return '搜索';
  if(kind==='tab')return '标签页';
  if(kind==='bookmark')return '书签';
  return '历史';
}
function itemIcon(kind){
  if(kind==='navigate')return 'globe';
  if(kind==='tab')return 'layers';
  if(kind==='bookmark')return 'star';
  if(kind==='search'||kind==='search-direct')return 'search';
  return 'history';
}
function pickValue(item){
  return item.kind==='search'||item.kind==='search-direct'?item.query:item.url;
}
function removable(item){
  return (item.kind==='history'||item.kind==='search')&&!!item.recordId;
}
function render(){
  menu.innerHTML=items.map((item,i)=>`<div class="omnibox-row ${i===activeIndex?'active':''}" role="option" aria-selected="${i===activeIndex}" data-index="${i}">
    <button type="button" class="omnibox-item" data-pick="${i}">
      <span class="omnibox-icon">${icon(itemIcon(item.kind))}</span>
      <span class="omnibox-title">${esc(item.title||item.url)}</span>
      <span class="omnibox-url">${esc(item.kind==='search'?'搜索历史':item.url)}</span>
      <span class="omnibox-badge">${badgeText(item.kind)}</span>
    </button>${removable(item)?`<button type="button" class="omnibox-remove" data-remove="${i}" title="从历史记录中移除" aria-label="从历史记录中移除">${icon('close')}</button>`:''}
  </div>`).join('');
}

function pick(index){
  const item=items[index];
  if(!item)return;
  void api.invoke('omnibox.pick',item.tabId?{tabId:item.tabId}:{url:pickValue(item)});
}
function removeItem(index){
  const item=items[index];
  if(!item||!removable(item))return;
  void api.invoke('omnibox.remove',{kind:item.kind,id:item.recordId});
}

let pressedAction=null;
menu.addEventListener('mousedown',e=>{e.preventDefault();});
menu.addEventListener('pointerdown',e=>{
  if(e.button!==0)return;
  const rmBtn=e.target.closest('[data-remove]');
  if(rmBtn){
    pressedAction={type:'remove',index:Number(rmBtn.dataset.remove)};
  }else{
    const pickBtn=e.target.closest('[data-pick]');
    pressedAction=pickBtn?{type:'pick',index:Number(pickBtn.dataset.pick)}:null;
  }
  void api.invoke('omnibox.hold',{hold:true});
});
menu.addEventListener('pointerup',e=>{
  if(e.button!==0)return;
  const rmBtn=e.target.closest('[data-remove]');
  const pickBtn=e.target.closest('[data-pick]');
  const action=pressedAction;
  pressedAction=null;
  void api.invoke('omnibox.hold',{hold:false});
  if(!action)return;
  if(action.type==='remove'&&rmBtn&&Number(rmBtn.dataset.remove)===action.index)removeItem(action.index);
  else if(action.type==='pick'&&pickBtn&&Number(pickBtn.dataset.pick)===action.index)pick(action.index);
});
menu.addEventListener('pointercancel',()=>{
  pressedAction=null;
  void api.invoke('omnibox.hold',{hold:false});
});
window.addEventListener('blur',()=>{
  if(pressedAction){
    pressedAction=null;
    void api.invoke('omnibox.hold',{hold:false});
  }
  void api.invoke('omnibox.close');
});

api.onEvent(event=>{
  if(event.type==='omnibox-data'){
    if(Array.isArray(event.items)){
      items=event.items;
    }else{
      const seen=new Set();
      const seenQueries=new Set();
      items=[];
      if(event.direct){
        const d=event.direct;
        if(d.kind==='navigate'&&d.url)seen.add(d.url);
        if(d.kind==='search-direct'&&d.query)seenQueries.add(d.query.toLowerCase());
        items.push(d);
      }
      for(const t of event.tabs??[]){if(t.url&&!seen.has(t.url)){seen.add(t.url);items.push({kind:'tab',tabId:t.id,title:t.title,url:t.url});}}
      for(const s of event.searchHistory??[]){if(s.query&&!seenQueries.has(s.query.toLowerCase())){seenQueries.add(s.query.toLowerCase());items.push({kind:'search',query:s.query,title:s.query,url:s.query});}}
      for(const b of event.bookmarks??[]){if(b.url&&!seen.has(b.url)){seen.add(b.url);items.push({kind:'bookmark',title:b.title,url:b.url});}}
      for(const h of event.history??[]){if(h.url&&!seen.has(h.url)){seen.add(h.url);items.push({kind:'history',title:h.title,url:h.url});}}
    }
    activeIndex=-1;
    render();
  }else if(event.type==='omnibox-nav'){
    if(!items.length)return;
    if(event.key==='ArrowDown'){activeIndex=(activeIndex+1)%items.length;render();void api.invoke('omnibox.preview',{url:pickValue(items[activeIndex])});}
    else if(event.key==='ArrowUp'){activeIndex=(activeIndex-1+items.length)%items.length;render();void api.invoke('omnibox.preview',{url:pickValue(items[activeIndex])});}
  }
});
