import {escapeHTML as escape} from './html.js';
import {bindDropdown} from './dropdown.js';


export function createToolsView(root,onSaveLimit=()=>{}){
  const find=id=>root.querySelector(`#${id}`);
  const search=find('tools-search');
  const list=find('tool-list'),pager=find('tools-pagination'),previous=find('tools-prev'),next=find('tools-next');
  let tools=[],limits={},page=1,pageSize=5,source='all',signature='';
  const keyFor=tool=>tool.limitKey??tool.name;
  const savedLimit=key=>Object.hasOwn(limits,key)?limits[key]:undefined;
  const limitFor=tool=>savedLimit(keyFor(tool))??savedLimit(tool.name)??50;
  function render(){
    const query=search.value.trim().toLowerCase();
    const filtered=tools.filter(t=>(source==='all'||t.sourceType===source)&&(!query||[t.name,t.description,t.sourceLabel].some(value=>String(value??'').toLowerCase().includes(query))));
    const pages=Math.max(1,Math.ceil(filtered.length/pageSize));
    page=Math.max(1,Math.min(page,pages));
    find('tools-count').textContent=`${filtered.length} / ${tools.length} 个工具`;
    const items=filtered.slice((page-1)*pageSize,page*pageSize);
    const nextSignature=JSON.stringify([items,items.map(limitFor)]);
    if(signature!==nextSignature){
      signature=nextSignature;
      list.innerHTML=items.map(t=>{
        const description=escape(t.description||'暂无描述');
        return `<article class="config-card tool-card"><div class="config-top"><h3 title="${escape(t.name)}">${escape(t.name)}</h3><span class="badge ${t.sourceType==='mcp'?'mcp':''}" title="${escape(t.sourceLabel)}">${escape(t.sourceLabel)}</span><form class="tool-limit-form" data-tool-name="${escape(t.name)}" data-limit-key="${escape(keyFor(t))}"><span>单轮上限</span><input type="number" min="1" max="500" step="1" value="${escape(limitFor(t))}" aria-label="${escape(t.name)} 单轮调用上限" required><span>次</span><button type="submit">保存</button></form></div><details class="tool-description"><summary aria-label="${escape(t.name)} 的说明（展开或收起）"><span>${description}</span><span class="tool-description-toggle" aria-hidden="true"></span></summary><p>${description}</p></details></article>`;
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
  list.onsubmit=event=>{
    const form=event.target.closest('.tool-limit-form');
    if(!form)return;
    event.preventDefault();
    const input=form.querySelector('input');
    void onSaveLimit(form.dataset.limitKey,Number(input.value),form.dataset.toolName);
  };
  return {render(nextTools,pending,nextLimits={}){
    tools=nextTools;
    limits=nextLimits;
    find('tools-notice').hidden=!pending.length;
    find('tools-notice').textContent=pending.length?`以下已启用的 MCP 服务尚未连接，连接后将自动加载其工具：${pending.join('、')}`:'';
    render();
  }};
}
