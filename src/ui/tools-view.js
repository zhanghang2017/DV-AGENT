import {escapeHTML as escape} from './html.js';
import {bindDropdown} from './dropdown.js';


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
      list.innerHTML=items.map(t=>{
        const description=escape(t.description||'暂无描述');
        return `<article class="config-card tool-card"><div class="config-top"><h3 title="${escape(t.name)}">${escape(t.name)}</h3><span class="badge ${t.sourceType==='mcp'?'mcp':''}" title="${escape(t.sourceLabel)}">${escape(t.sourceLabel)}</span></div><details class="tool-description"><summary aria-label="${escape(t.name)} 的说明（展开或收起）"><span>${description}</span><span class="tool-description-toggle" aria-hidden="true"></span></summary><p>${description}</p></details></article>`;
      }).join('')||'<div class="empty-list">没有匹配的工具。</div>';
    }
    pager.hidden=!filtered.length;
    find('tools-page-info').textContent=`共 ${filtered.length} 项 · 第 ${page} / ${pages} 页`;
    previous.disabled=page===1;next.disabled=page===pages;
    if(!filtered.length)sizePicker.close();
    if(root.hidden||!root.getClientRects().length){sourcePicker.close();sizePicker.close();}
  }
  const sourcePicker=bindDropdown(find('tools-source'),find('tools-source-menu'),option=>{source=option.dataset.source;page=1;render();},{attribute:'source'});
  const sizePicker=bindDropdown(find('tools-page-size'),find('tools-page-size-menu'),option=>{pageSize=Number(option.dataset.pageSize);page=1;render();list.scrollIntoView({block:'start',behavior:'instant'});},{attribute:'pageSize'});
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
