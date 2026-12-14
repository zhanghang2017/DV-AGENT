import {icon} from './icons.js';

export const MAX_SHARED_TABS=10;

export function tabOrigin(rawUrl){
  if(typeof rawUrl!=='string'||!rawUrl.trim())return '';
  try{
    const parsed=new URL(rawUrl);
    return parsed.protocol==='http:'||parsed.protocol==='https:'?parsed.origin:'';
  }catch{
    return '';
  }
}

export function mentionQuery(text,start,end=start){
  if(typeof text!=='string'||start!==end||start<1||start>text.length)return null;
  const before=text.slice(0,start);
  const match=/(?:^|\s)@([^\s@]*)$/u.exec(before);
  if(!match)return null;
  const atIndex=before.lastIndexOf('@');
  return {query:match[1].toLowerCase(),start:atIndex,end:start};
}

export function matchingShareableTabs(tabs,activeTabId,sharedIds=[],query=''){
  if(!Array.isArray(tabs))return [];
  const shared=new Set(Array.isArray(sharedIds)?sharedIds:[]);
  const q=String(query??'').trim().toLowerCase();
  const limitReached=shared.size>=MAX_SHARED_TABS;
  return tabs
    .filter(tab=>tab&&tab.id&&tab.id!==activeTabId&&!tab.hidden)
    .map(tab=>{
      const origin=tabOrigin(tab.url);
      return {
        id:String(tab.id),
        title:String(tab.title||tab.url||'未命名标签页').trim(),
        url:String(tab.url||''),
        origin,
        favicon:typeof tab.favicon==='string'?tab.favicon:'',
        isShared:shared.has(String(tab.id)),
      };
    })
    .filter(item=>Boolean(item.origin))
    .filter(item=>!q||item.title.toLowerCase().includes(q)||item.origin.toLowerCase().includes(q)||item.url.toLowerCase().includes(q))
    .map(item=>({...item,disabled:!item.isShared&&limitReached}));
}

export function createTabPicker({input,popup,list,notice,trigger,getTabs,getActiveTabId,getSharedIds,onSelect,onVisibilityChange}){
  let options=[],optionNodes=[],active=0,forcedQuery=null;
  let composing=false;
  const isOpen=()=>!popup.hidden;
  const currentMention=()=>forcedQuery!==null?{query:forcedQuery,start:null,end:null}:mentionQuery(input.value,input.selectionStart,input.selectionEnd);

  function close(){
    forcedQuery=null;
    if(!isOpen())return;
    popup.hidden=true;
    input.setAttribute('aria-expanded','false');
    input.removeAttribute('aria-activedescendant');
    notice.textContent='';
    onVisibilityChange?.();
  }

  function highlight(index,scroll=false){
    active=index;
    for(const [position,option] of optionNodes.entries()){
      option.setAttribute('aria-selected',String(position===active));
    }
    const option=optionNodes[active];
    if(option){
      input.setAttribute('aria-activedescendant',option.id);
      if(scroll)option.scrollIntoView({block:'nearest'});
    }else{
      input.removeAttribute('aria-activedescendant');
    }
  }

  function select(item){
    const mention=currentMention();
    if(!item||item.disabled||!mention||!isOpen())return;
    close();
    onSelect(item,mention);
    input.focus();
  }

  function update(){
    const mention=currentMention();
    const tabs=getTabs?.();
    if(composing||!mention||!Array.isArray(tabs)||input.disabled){
      close();
      return;
    }
    const wasOpen=isOpen(),previous=wasOpen?options[active]:null;
    options=matchingShareableTabs(tabs,getActiveTabId?.(),getSharedIds?.(),mention.query);
    optionNodes=options.map((item,index)=>{
      const option=document.createElement('div');
      option.id='tab-option-'+index;
      option.className='skill-option tab-option';
      option.setAttribute('role','option');
      if(item.disabled)option.setAttribute('aria-disabled','true');
      option.setAttribute('aria-label',[item.title,item.origin,item.isShared?'已共享':''].filter(Boolean).join('，'));
      option.title=`${item.title} · ${item.origin}`;

      const symbol=document.createElement('span');
      symbol.className='skill-option-icon tab-option-icon';
      symbol.setAttribute('aria-hidden','true');
      if(item.favicon){
        const img=document.createElement('img');
        img.className='tab-option-favicon';
        img.src=item.favicon;
        img.alt='';
        img.onerror=()=>{symbol.innerHTML=icon('globe');};
        symbol.append(img);
      }else{
        symbol.innerHTML=icon('globe');
      }

      const title=document.createElement('span');
      title.className='skill-option-title';
      title.textContent=item.title;

      const detail=document.createElement('span');
      detail.className='skill-option-detail';
      detail.textContent=item.origin+(item.isShared?' · 已添加':'');

      const check=document.createElement('span');
      check.className='skill-option-check';
      check.setAttribute('aria-hidden','true');
      check.innerHTML=item.isShared?icon('check'):'';

      option.append(symbol,title,detail,check);
      option.addEventListener('mousedown',event=>event.preventDefault());
      option.addEventListener('click',()=>select(item));
      return option;
    });
    list.replaceChildren(...optionNodes);
    popup.hidden=false;
    input.setAttribute('aria-expanded','true');
    const sharedCount=(getSharedIds?.()??[]).length;
    notice.textContent=options.length
      ?(sharedCount>=MAX_SHARED_TABS?`最多共享 ${MAX_SHARED_TABS} 个标签页（可点击已选移除）`:'↑↓ 选择 · Enter 添加或取消共享')
      :'没有其他可共享的网页标签';
    highlight(Math.max(0,options.findIndex(item=>item.id===previous?.id)));
    if(!wasOpen)onVisibilityChange?.();
  }

  const dismissForcedOnInput=()=>{
    if(forcedQuery!==null){
      forcedQuery=null;
      if(isOpen()&&!currentMention())close();
    }
  };
  input.addEventListener('compositionstart',()=>{composing=true;close();});
  input.addEventListener('input',()=>{forcedQuery=null;});
  input.addEventListener('compositionend',()=>{composing=false;update();});
  input.addEventListener('blur',close);
  input.addEventListener('pointerdown',dismissForcedOnInput);
  input.addEventListener('click',()=>{forcedQuery=null;if(isOpen()&&!currentMention())close();});
  document.addEventListener('pointerdown',event=>{
    if(event.target!==input&&!popup.contains(event.target)&&!trigger?.contains(event.target))close();
  });

  return {
    isOpen,close,update,
    show(value=''){input.focus();forcedQuery=value;update();},
    handleKey(event){
      if(composing||event.isComposing||event.keyCode===229)return true;
      if(!isOpen())return false;
      if(event.key==='Tab'){
        const item=options[active];
        if(event.shiftKey||event.ctrlKey||event.altKey||event.metaKey||!item||!currentMention()){
          close();
          return false;
        }
        event.preventDefault();event.stopPropagation();select(item);return true;
      }
      if(['ArrowLeft','ArrowRight','Home','End'].includes(event.key)||(event.key==='Enter'&&event.shiftKey)){
        close();return false;
      }
      if(!['Escape','Enter','ArrowDown','ArrowUp'].includes(event.key))return false;
      event.preventDefault();event.stopPropagation();
      if(event.key==='Escape')close();
      if(event.key==='Enter')select(options[active]);
      if(options.length&&(event.key==='ArrowDown'||event.key==='ArrowUp')){
        const step=event.key==='ArrowDown'?1:-1;
        highlight((active+step+options.length)%options.length,true);
      }
      return true;
    },
  };
}
