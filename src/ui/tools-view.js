import {icon} from './icons.js';

const escape=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

export function createToolsView(root){
  const find=id=>root.querySelector(`#${id}`);
  const search=find('tools-search');
  const list=find('tool-list'),pager=find('tools-pagination'),previous=find('tools-prev'),next=find('tools-next');
  let tools=[],page=1,pageSize=5,source='all',signature='';
  function render(){
    const query=search.value.trim().toLowerCase();
    const filtered=tools.filter(t=>(source==='all'||t.sourceType===source)&&(!query||[t.name,t.description,t.sourceLabel].some(value=>String(value??'').toLowerCase().includes(query))));
    const pages=Math.max(1,Math.ceil(filtered.length/pageSize));
    page=Math.max(1,Math.min(page,pages));
    find('tools-count').textContent=`${filtered.length} / ${tools.length} 个工具`;
    const items=filtered.slice((page-1)*pageSize,page*pageSize);
    const nextSignature=JSON.stringify(items);
    if(signature!==nextSignature){
      signature=nextSignature;
      list.innerHTML=items.map(t=>`<article class="config-card tool-card"><div class="config-top"><h3>${escape(t.name)}</h3><span class="badge ${t.sourceType==='mcp'?'mcp':''}">${escape(t.sourceLabel)}</span></div><p>${escape(t.description||'暂无描述')}</p></article>`).join('')||'<div class="empty-list">没有匹配的工具。</div>';
    }
    pager.hidden=!filtered.length;
    find('tools-page-info').textContent=`共 ${filtered.length} 项 · 第 ${page} / ${pages} 页`;
    previous.disabled=page===1;next.disabled=page===pages;
    if(!filtered.length)sizePicker.close();
    if(root.hidden||!root.getClientRects().length){sourcePicker.close();sizePicker.close();}
  }
  function bindPicker(button,menu,select){
    const options=[...menu.querySelectorAll('[role=menuitemradio]')];
    let open=false;
    function close(focus=false){
      open=false;menu.hidden=true;button.setAttribute('aria-expanded','false');
      if(focus)button.focus();
    }
    function show(edge){
      open=true;menu.hidden=false;button.setAttribute('aria-expanded','true');
      (edge==='first'?options[0]:edge==='last'?options.at(-1):options.find(o=>o.getAttribute('aria-checked')==='true')).focus();
    }
    button.onclick=()=>open?close():show();
    button.onkeydown=event=>{
      if(['ArrowDown','ArrowUp'].includes(event.key)){event.preventDefault();show(event.key==='ArrowDown'?'first':'last');}
    };
    for(const option of options)option.onclick=()=>{
      button.querySelector('.source-label').textContent=option.querySelector('.source-label').textContent;
      for(const item of options){const selected=item===option;item.setAttribute('aria-checked',String(selected));item.querySelector('.source-check').innerHTML=selected?icon('check'):'';}
      close(true);select(option);
    };
    menu.onkeydown=event=>{
      if(event.key==='Escape'){event.preventDefault();event.stopPropagation();close(true);}
      else if(['ArrowDown','ArrowUp','Home','End'].includes(event.key)){
        event.preventDefault();const index=options.indexOf(document.activeElement);
        options[event.key==='Home'?0:event.key==='End'?options.length-1:(index+(event.key==='ArrowDown'?1:-1)+options.length)%options.length].focus();
      }else if(event.key==='Enter'||event.key===' '){event.preventDefault();document.activeElement?.click();}
      else if(event.key==='Tab')close();
    };
    document.addEventListener('pointerdown',event=>{if(open&&!menu.contains(event.target)&&!button.contains(event.target))close();});
    document.addEventListener('focusin',event=>{if(open&&!menu.contains(event.target)&&!button.contains(event.target))close();});
    return {close};
  }
  const sourcePicker=bindPicker(find('tools-source'),find('tools-source-menu'),option=>{source=option.dataset.source;page=1;render();});
  const sizePicker=bindPicker(find('tools-page-size'),find('tools-page-size-menu'),option=>{pageSize=Number(option.dataset.pageSize);page=1;render();list.scrollIntoView({block:'start',behavior:'instant'});});
  search.oninput=()=>{page=1;render();};
  function turn(delta){page+=delta;render();list.scrollIntoView({block:'start',behavior:'instant'});}
  previous.onclick=()=>turn(-1);next.onclick=()=>turn(1);
  return {render(nextTools,pending){
    tools=nextTools;
    find('tools-notice').hidden=!pending.length;
    find('tools-notice').textContent=pending.length?`以下已启用的 MCP 服务尚未连接，连接后将自动加载其工具：${pending.join('、')}`:'';
    render();
  }};
}
