import {escapeHTML as esc} from './html.js';
import {icon} from './icons.js';

const api=window.agentBrowser;
const menu=document.getElementById('omnibox-menu');
let items=[];
let activeIndex=-1;

function render(){
  menu.innerHTML=items.map((item,i)=>`<button type="button" class="omnibox-item ${i===activeIndex?'active':''}" role="option" aria-selected="${i===activeIndex}" data-index="${i}">
    <span class="omnibox-icon">${icon(item.kind==='tab'?'layers':item.kind==='bookmark'?'star':item.kind==='search'?'search':'history')}</span>
    <span class="omnibox-title">${esc(item.title||item.url)}</span>
    <span class="omnibox-url">${esc(item.kind==='search'?'搜索历史':item.url)}</span>
    <span class="omnibox-badge">${item.kind==='tab'?'标签页':item.kind==='bookmark'?'书签':item.kind==='search'?'搜索':'历史'}</span>
  </button>`).join('');
}

function pick(index){
  const item=items[index];
  if(!item)return;
  void api.invoke('omnibox.pick',item.tabId?{tabId:item.tabId}:{url:item.kind==='search'?item.query:item.url});
}

menu.addEventListener('mousedown',e=>{e.preventDefault();});
menu.addEventListener('click',e=>{
  const btn=e.target.closest('[data-index]');
  if(btn)pick(Number(btn.dataset.index));
});

api.onEvent(event=>{
  if(event.type==='omnibox-data'){
    const seen=new Set();
    const seenQueries=new Set();
    items=[];
    for(const t of event.tabs??[]){if(t.url&&!seen.has(t.url)){seen.add(t.url);items.push({kind:'tab',tabId:t.id,title:t.title,url:t.url});}}
    for(const s of event.searchHistory??[]){if(s.query&&!seenQueries.has(s.query.toLowerCase())){seenQueries.add(s.query.toLowerCase());items.push({kind:'search',query:s.query,title:s.query,url:s.query});}}
    for(const b of event.bookmarks??[]){if(b.url&&!seen.has(b.url)){seen.add(b.url);items.push({kind:'bookmark',title:b.title,url:b.url});}}
    for(const h of event.history??[]){if(h.url&&!seen.has(h.url)){seen.add(h.url);items.push({kind:'history',title:h.title,url:h.url});}}
    activeIndex=-1;
    render();
  }else if(event.type==='omnibox-nav'){
    if(!items.length)return;
    if(event.key==='ArrowDown'){activeIndex=(activeIndex+1)%items.length;render();void api.invoke('omnibox.preview',{url:items[activeIndex].kind==='search'?items[activeIndex].query:items[activeIndex].url});}
    else if(event.key==='ArrowUp'){activeIndex=(activeIndex-1+items.length)%items.length;render();void api.invoke('omnibox.preview',{url:items[activeIndex].kind==='search'?items[activeIndex].query:items[activeIndex].url});}
  }
});
