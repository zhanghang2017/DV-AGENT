import { marked } from './vendor/marked.esm.js';
import DOMPurify from './vendor/purify.es.mjs';
import {icon,mountIcons} from './icons.js';
import {createComposer} from './composer.js';
import {createModelPicker} from './model-picker.js';
import {createToolsView} from './tools-view.js';
mountIcons();
const api=window.agentBrowser,$=id=>document.getElementById(id);
const toolsView=createToolsView($('section-tools'));
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let currentChat=null,chatItems=[],historyCursor=null,historyExpanded=false;
let historyQuery='',historyRevision=0,historyRequest=0,historyTimer,historyMenu='',historyLoading=false,historyLoadingMode='';
$('history').setAttribute('aria-label','历史对话');
$('history-back').setAttribute('aria-label','返回聊天');
$('history-search').placeholder='搜索';$('history-search').setAttribute('aria-label','搜索历史对话标题');
$('history-delete-title').textContent='删除对话？';$('history-delete-text').textContent='这将删除该对话及其执行记录，无法恢复。';
$('history-delete-cancel').textContent='取消';$('history-delete-confirm').textContent='删除';
const pinIcon=icon('pin');
function historyGroup(chat){
  if(chat.pinned)return '置顶';
  const date=new Date(chat.updated??0),today=new Date();today.setHours(0,0,0,0);
  const yesterday=new Date(today);yesterday.setDate(yesterday.getDate()-1);
  if(date>=today)return '今天';if(date>=yesterday)return '昨天';
  return `${date.getFullYear()}年${date.getMonth()+1}月${date.getDate()}日`;
}
function renderHistory(){
  const sorted=[...chatItems].sort((a,b)=>Number(b.pinned)-Number(a.pinned)||(b.updated??0)-(a.updated??0)||(a.id<b.id?1:a.id>b.id?-1:0));
  let group='';
  $('history-list').innerHTML=sorted.map(c=>{
    const next=historyGroup(c),heading=next!==group?`<h3 class="history-group">${esc(next)}</h3>`:'';group=next;
    return `${heading}<div class="history-item ${c.id===chatId?'selected':''} ${c.pinned?'pinned':''} ${historyMenu===c.id?'menu-open':''}"><button class="history-title" data-chat="${esc(c.id)}" title="${esc(c.title)}" ${c.id===chatId?'aria-current="true"':''}>${esc(c.title)}</button><div class="history-actions"><button data-pin-chat="${esc(c.id)}" data-pinned="${!c.pinned}" title="${c.pinned?'取消置顶':'置顶'}" aria-label="${c.pinned?'取消置顶':'置顶'}">${pinIcon}</button><button data-history-menu="${esc(c.id)}" aria-label="更多操作" aria-haspopup="menu" aria-expanded="${historyMenu===c.id}">${icon('more')}</button></div>${historyMenu===c.id?`<div class="history-menu" role="menu"><button role="menuitem" data-pin-chat="${esc(c.id)}" data-pinned="${!c.pinned}">${c.pinned?'取消置顶':'置顶'}</button><button role="menuitem" class="danger" data-delete-chat="${esc(c.id)}" ${state.running?.chatId===c.id?'disabled title="请先停止任务"':''}>删除对话</button></div>`:''}</div>`;
  }).join('')||`<p class="history-empty">${historyLoading?'正在加载…':historyQuery?'未找到匹配对话':'暂无历史对话'}</p>`;
  if(historyCursor)$('history-list').innerHTML+=`<button class="history-more" data-history-more ${historyLoading&&historyLoadingMode!=='refresh'?'disabled':''}>${historyLoading&&historyLoadingMode==='more'?'正在加载…':'加载更多'}</button>`;
}
async function loadHistory(mode='refresh'){
  if(mode==='refresh'&&historyLoading)return;
  const revision=historyRevision,request=++historyRequest,query=historyQuery,cursor=mode==='more'?historyCursor:undefined;
  historyLoading=true;historyLoadingMode=mode;
  try{
    const page=await call('chat.list',{query,cursor});
    if(revision!==historyRevision||request!==historyRequest)return;
    chatItems=mode==='more'?[...chatItems,...page.items.filter(c=>!chatItems.some(v=>v.id===c.id))]:mode==='refresh'&&historyExpanded?[...page.items,...chatItems.filter(c=>!page.items.some(v=>v.id===c.id))]:page.items;
    if(mode!=='refresh'||!historyExpanded)historyCursor=page.nextCursor;
    if(mode==='more')historyExpanded=true;
  }finally{if(revision===historyRevision&&request===historyRequest){historyLoading=false;historyLoadingMode='';if(state)renderHistory();}}
}
async function resetHistory(){historyRevision++;historyExpanded=false;historyCursor=null;chatItems=[];historyMenu='';$('history-list').scrollTop=0;const loading=loadHistory('reset');renderHistory();await loading;}
function showHistory(open){
  if(open)modelPicker.close(false);
  $('history').hidden=!open;$('ai-panel').classList.toggle('history-open',open);historyMenu='';
  if(open){renderHistory();$('history-search').focus();}
  else{clearTimeout(historyTimer);historyQuery='';$('history-search').value='';historyRevision++;historyLoading=false;historyExpanded=false;historyCursor=null;chatItems=[];$('chat-history').focus();void loadHistory('reset').catch(()=>{});}
}
const DEFAULT_CONTEXT_WINDOW=131072,CONTEXT_RING_C=43.9823;
const formatTokens=n=>n>=1024&&n%1024===0?`${n/1024}K`:n>=1000?`${(n/1000).toFixed(1).replace(/\.0$/,'')}K`:String(n);
function estimateTextTokens(text){
  if(!text)return 0;let nonAscii=0;
  for(let i=0;i<text.length;i++)if(text.charCodeAt(i)>127)nonAscii++;
  return Math.ceil(nonAscii*1.5+(text.length-nonAscii)/3.5);
}
function estimateChatTokens(chat){
  if(!chat)return 0;
  if(typeof chat.context?.tokens==='number')return chat.context.tokens;
  const upto=Number.isInteger(chat.compact?.upto)?chat.compact.upto:0;
  let total=chat.compact?.summary?estimateTextTokens(chat.compact.summary)+8:0;
  for(const m of chat.messages?.items??[]){
    if(typeof m._position==='number'&&m._position<upto)continue;
    total+=8+estimateTextTokens(typeof m.content==='string'?m.content:'');
    if(m.tool_calls)total+=estimateTextTokens(JSON.stringify(m.tool_calls));
  }
  return total;
}
function renderContextMeter(){
  const model=state?.settings?.models?.find(m=>m.id===modelChoice);
  const limit=model?.contextWindow||DEFAULT_CONTEXT_WINDOW;
  const used=estimateChatTokens(currentChat);
  const ratio=Math.min(1,Math.max(0,used/limit));
  const pct=Math.round(ratio*100);
  $('context-ring-fill').style.strokeDashoffset=(CONTEXT_RING_C*(1-ratio)).toFixed(2);
  $('context-percent').textContent=`${pct}%`;
  $('context-meter').dataset.level=pct>=85?'high':pct>=65?'warn':'ok';
  $('context-meter').title=`上下文约 ${formatTokens(used)} / ${formatTokens(limit)} tokens (${pct}%)${currentChat?.context?.compacted||currentChat?.compact?.summary?' · 已自动压缩':''}`;
}
let state,chatId='',section='models',modelChoice='',toastTimer,refreshing=false,refreshAgain=false;
let windowMaximized=false,windowRevision=0;
const modelPicker=createModelPicker({button:$('chat-model'),menu:$('model-menu'),
  select:id=>{modelChoice=id;renderComposer();},configure:()=>openSettings()});
function renderWindow(){
  const button=document.querySelector('[data-window="maximize"]'),label=windowMaximized?'还原':'最大化';
  button.innerHTML=icon(windowMaximized?'restore':'maximize');button.title=label;button.setAttribute('aria-label',label);
}
document.querySelectorAll('button[title]:not([aria-label])').forEach(button=>button.setAttribute('aria-label',button.title));
document.querySelector('[data-window="minimize"]').title='最小化';
document.querySelector('[data-window="close"]').title='关闭窗口';
const backendNotice=document.createElement('div');backendNotice.className='permission';backendNotice.id='backend-notice';backendNotice.hidden=true;
backendNotice.innerHTML='<span id="backend-message"></span> <button id="backend-reconnect" class="text-button">重新连接</button>';
$('messages').before(backendNotice);
$('backend-reconnect').onclick=()=>act('backend.restart');
function toast(text){$('toast').textContent=String(text);$('toast').hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').hidden=true,6000);}
async function call(method,args={}){try{return await api.invoke(method,args);}catch(e){toast(e.message.replace(/^Error invoking remote method '[^']+': Error: /,''));throw e;}}
const act=(method,args={})=>call(method,args).catch(()=>{});
const composer=createComposer({
  status:()=>({ready:state?.backend?.status==='ready',running:!!state?.running,hasModel:!!modelChoice}),
  getText:()=>$('prompt').value,setText:text=>{$('prompt').value=text;},
  configure:()=>{openSettings();toast('请先添加模型连接');},changed:renderComposer,
  submit:async text=>{
    const modelId=modelChoice,target=chatId||await call('chat.new');
    if(!chatId)chatId=target;
    await call('chat.send',{chatId:target,text,modelId});
    state=await api.invoke('state');render();void refresh();$('messages').scrollTop=$('messages').scrollHeight;
  },
  stop:async()=>{await call('chat.stop');state=await api.invoke('state');render();void refresh();}
});
function renderComposer(){
  const phase=composer.phase(),stopping=phase==='stopping',working=phase==='submitting'||stopping;
  const showStop=phase==='running'||stopping,button=$(showStop?'stop':'send');
  $('send').hidden=showStop;$('stop').hidden=!showStop;
  $('send').disabled=phase!=='ready';$('stop').disabled=stopping||state?.backend?.status!=='ready';
  if(state){
    modelPicker.render(state.settings.models,modelChoice,!!state.running||phase==='submitting'||state.backend?.status!=='ready');
    if(!state.side||state.settingsOpen)modelPicker.close(false);
  }
  renderContextMeter();
  const label=phase==='submitting'?'正在发送':stopping?'正在停止':showStop?'停止生成':phase==='offline'?'AI 后端未就绪':phase==='empty'?'输入消息后发送':'发送消息';
  button.dataset.phase=phase;button.title=label;button.setAttribute('aria-label',label);button.setAttribute('aria-busy',String(working));
  button.innerHTML=icon(working?'loading':showStop?'stop':'send',working?'icon-spin':'');
}
function markdown(text){return DOMPurify.sanitize(marked.parse(text??'',{breaks:true}),{FORBID_TAGS:['img','iframe','style','form','input','button'],FORBID_ATTR:['style']});}
async function refresh(){
  if(refreshing){refreshAgain=true;return;}refreshing=true;
  try{
    const revision=windowRevision;state=await api.invoke('state');
    if(revision===windowRevision)windowMaximized=!!state.window?.maximized;
    else state.window={maximized:windowMaximized};
    await loadHistory();
    chatId=chatId||state.activeChat||chatItems[0]?.id||'';
    let detail=chatId?await api.invoke('chat.get',{id:chatId}):null;
    if(!detail&&chatId){chatId=state.activeChat||'';detail=chatId?await api.invoke('chat.get',{id:chatId}):null;}
    if(detail&&currentChat?.id===detail.id){
      for(const key of ['messages','traces']){const latest=detail[key];latest.items=[...currentChat[key].items.filter(v=>!latest.items.some(n=>n._position===v._position)),...latest.items].sort((a,b)=>a._position-b._position);latest.nextCursor=currentChat[key].nextCursor===null?null:Math.min(currentChat[key].nextCursor,latest.nextCursor??Infinity);if(latest.nextCursor===Infinity)latest.nextCursor=null;}
    }
    currentChat=detail;render();
  }catch(error){toast(error.message);}finally{refreshing=false;if(refreshAgain){refreshAgain=false;void refresh();}}
}
async function selectChat(id){chatId=id;currentChat=null;await call('chat.select',{id});await refresh();}
function render(){
  renderWindow();
  const ready=state.backend?.status==='ready';
  backendNotice.hidden=ready;$('backend-message').textContent=state.backend?.message||'AI 后端正在启动…';
  $('backend-reconnect').hidden=!['failed','stopped'].includes(state.backend?.status);
  for(const id of ['prompt','skill-import'])$(id).disabled=!ready;
  const active=state.tabs.find(t=>t.id===state.active);
  $('tabs').innerHTML=state.tabs.map(t=>`<div class="tab ${t.id===state.active?'active':''}" role="tab" tabindex="0" aria-selected="${t.id===state.active}" data-tab="${esc(t.id)}"><span class="tab-glyph">${icon(t.loading?'loading':'globe',t.loading?'icon-spin':'')}</span><span class="tab-title">${esc(t.title)}</span><button class="tab-close" data-close-tab="${esc(t.id)}" aria-label="关闭标签页">${icon('close')}</button></div>`).join('');
  if(document.activeElement!==$('url'))$('url').value=active?.url??'';
  $('back').disabled=!active?.back;$('forward').disabled=!active?.forward;$('reload').innerHTML=icon(active?.loading?'close':'reload');$('reload').title=active?.loading?'\u505c\u6b62\u52a0\u8f7d':'\u5237\u65b0';$('reload').setAttribute('aria-label',$('reload').title);
  document.body.classList.toggle('side',state.side);$('ai-panel').hidden=!state.side;$('ai-toggle').classList.toggle('active',state.side);
  $('new-page').hidden=!!active?.url||state.settingsOpen;$('page-error').hidden=!active?.error||state.settingsOpen;$('page-error-text').textContent=active?.error??'';
  $('settings-page').hidden=!state.settingsOpen;
  for(const id of ['models','skills','mcp','tools','browser'])$('section-'+id).hidden=id!==section;
  document.querySelectorAll('[data-section]').forEach(e=>e.classList.toggle('selected',e.dataset.section===section));
  renderConfigs();
  const chat=currentChat;
  if(!state.settings.models.some(m=>m.id===modelChoice))modelChoice=state.settings.models.some(m=>m.id===chat?.modelId)?chat.modelId:state.settings.selectedModel;
  renderHistory();
  renderMessages();
  const busy=!!state.running;renderComposer();
  $('task-status').textContent=busy?`执行中 · ${state.tabs.find(t=>t.id===state.running.tabId)?.title??'目标标签'}`:'以当前标签页为任务起点';
  const permission=state.permission;$('permission').hidden=!permission;$('permission-detail').textContent=permission?.detail??'';
}
function renderMessages(){
  const chat=currentChat?{...currentChat,messages:currentChat.messages.items,traces:currentChat.traces.items}:null,box=$('messages');const nearBottom=box.scrollHeight-box.scrollTop-box.clientHeight<100;
  if(!chat?.messages.length){box.innerHTML=`<div class="welcome"><div class="welcome-icon">${icon('sparkle')}</div><h2>你好，今天想探索什么？</h2><p>我可以和你聊聊，也可以阅读网页、<br>查找信息，或帮你完成页面上的操作。</p><button class="suggestion" data-prompt="总结当前网页的主要内容">总结当前网页<span>${icon('external')}</span></button><button class="suggestion" data-prompt="告诉我你能帮我做什么">看看你能做什么<span>${icon('external')}</span></button><button class="suggestion" data-configure>连接模型，开始对话<span>${icon('plus')}</span></button></div>`;return;}
  box.innerHTML=(currentChat.messages.nextCursor!==null?'<button data-messages-more>加载更早消息</button>':'')+(currentChat.traces.nextCursor!==null?'<button data-traces-more>加载更早执行记录</button>':'')+chat.messages.filter(m=>m.role==='user'||m.role==='assistant'&&m.content).map(m=>`<div class="message ${m.role}">${m.role==='user'?esc(m.content):markdown(m.content)}</div>`).join('');
  if(chat.traces.length){box.innerHTML+=`<details class="trace-group" ${state.running?.chatId===chatId?'open':''}><summary>${state.running?.chatId===chatId?'<span class="busy-dot"></span>':''}工具执行记录 · ${chat.traces.length}</summary>${chat.traces.map(t=>`<div class="trace"><b>${esc(t.name)}</b> · ${esc(t.status)}<pre>${esc(t.detail||t.target||'')}</pre></div>`).join('')}</details>`;}
  if(nearBottom)box.scrollTop=box.scrollHeight;
}
function renderConfigs(){
  $('model-list').innerHTML=state.settings.models.map(m=>`<article class="config-card"><div class="config-top"><h3>${esc(m.name)}</h3><span class="badge">OpenAI 兼容</span></div><p>${esc(m.model)}</p><div class="meta">${esc(m.baseURL)}<br>上下文 · ${esc(formatTokens(m.contextWindow||DEFAULT_CONTEXT_WINDOW))} · API Key · ${m.hasKey?'••••••••':'未设置'}</div><div class="config-actions"><button data-model-edit="${esc(m.id)}">编辑</button><button data-model-test="${esc(m.id)}">测试连接</button><button data-model-remove="${esc(m.id)}">移除</button></div></article>`).join('')||'<div class="empty-list">还没有模型连接<br>添加 Base URL、API Key 和模型 ID，即可开始。</div>';
  $('skill-list').innerHTML=state.settings.skills.map(s=>`<article class="config-card"><div class="config-top"><h3>${esc(s.name)}</h3><span class="badge">${s.enabled?'已启用':'已停用'}</span></div><p>${esc(s.description)}</p><div class="meta">${esc(s.directory)}</div><div class="config-actions"><button data-skill-read="${esc(s.id)}">查看说明</button><button data-skill-toggle="${esc(s.id)}" data-enabled="${!s.enabled}">${s.enabled?'停用':'启用'}</button><button data-skill-remove="${esc(s.id)}">移除</button></div><pre id="skill-preview-${esc(s.id)}" class="skill-preview" hidden></pre></article>`).join('')||'<div class="empty-list">将熟悉的工作方法带给助手<br>导入一个包含 SKILL.md 的本地目录。</div>';
  $('mcp-list').innerHTML=state.settings.mcp.map(m=>{
    const status=state.mcp.find(x=>x.id===m.id),builtin=m.type==='builtin',busy=!!state.running;
    const tools=status?.tools??[];
    return `<article class="config-card"><div class="config-top"><h3>${esc(m.name)}</h3><span class="badge">${builtin?'内置 · Filesystem':m.type==='stdio'?'本地 stdio':'Streamable HTTP'}</span></div><p>${m.enabled?esc(status?.status||'未连接'):'已停用'} · ${tools.length} 个工具</p><div class="meta">${esc(builtin?m.directory:m.command||m.url)}${builtin?'':`<br>敏感配置 · ${m.hasSecrets?'••••••••':'未设置'}`}</div>${builtin?'<p class="field-hint">AI 仅可在此工作目录内读取和写入文件，无需 API Key。</p>':''}${tools.length?`<details><summary>查看 ${tools.length} 个工具</summary><p>${tools.map(t=>esc(t.name)).join(' · ')}</p></details>`:''}<div class="config-actions">${builtin?`<button data-filesystem-choose ${busy?'disabled':''}>选择目录</button><button data-filesystem-open>打开目录</button>`:`<button data-mcp-edit="${esc(m.id)}" ${busy?'disabled':''}>编辑</button>`}<button data-mcp-test="${esc(m.id)}" ${busy?'disabled':''}>测试连接</button><button data-mcp-toggle="${esc(m.id)}" data-enabled="${!m.enabled}" ${busy?'disabled':''}>${m.enabled?'停用':'启用'}</button>${builtin?'':`<button data-mcp-remove="${esc(m.id)}" ${busy?'disabled':''}>移除</button>`}</div></article>`;
  }).join('')||'<div class="empty-list">连接你的工具与服务<br>支持本地 stdio 和远程 Streamable HTTP。</div>';
  renderTools();
}
function renderTools(){
  const mcpConfigs=new Map((state.settings.mcp??[]).map(c=>[c.id,c]));
  const mcpTools=[];
  const pendingMcp=[];
  for(const m of state.mcp??[]){
    const cfg=mcpConfigs.get(m.id);
    if(!cfg?.enabled)continue;
    if(m.status!=='已连接')pendingMcp.push(`${cfg.name}（${m.status||'未连接'}）`);
    for(const t of m.tools??[]){
      mcpTools.push({name:t.name,description:t.description||t.name,sourceType:'mcp',sourceLabel:`MCP · ${cfg.name}`});
    }
  }
  const allTools=[...(state.builtinTools??[]),...mcpTools];
  toolsView.render(allTools,pendingMcp);
}
function openSettings(part='models'){section=part;act('settings',{open:true});}
function editModel(id){const m=state.settings.models.find(m=>m.id===id);$('model-form').hidden=false;$('model-id').value=m?.id??'';$('model-name').value=m?.name??'';$('model-base').value=m?.baseURL??'';$('model-name-id').value=m?.model??'';$('model-context').value=m?.contextWindow??DEFAULT_CONTEXT_WINDOW;$('model-key').value='';$('model-key').placeholder=m?.hasKey?'已保存 · 留空保留':'输入 API Key（可选）';$('model-form-title').textContent=m?'编辑模型':'添加模型';$('model-form').scrollIntoView({behavior:'smooth',block:'start'});$('model-name').focus();}
function mcpType(){const http=$('mcp-type').value==='http';$('mcp-http').hidden=!http;$('mcp-stdio').hidden=http;}
function editMCP(id){const m=state.settings.mcp.find(m=>m.id===id);$('mcp-form').hidden=false;$('mcp-id').value=m?.id??'';$('mcp-name').value=m?.name??'';$('mcp-type').value=m?.type??'stdio';$('mcp-command').value=m?.command??'';$('mcp-args').value=JSON.stringify(m?.args??[],null,2);$('mcp-url').value=m?.url??'';$('mcp-secrets').value='';$('mcp-enabled').checked=m?.enabled??false;mcpType();$('mcp-form').scrollIntoView({behavior:'smooth',block:'start'});$('mcp-name').focus();}
$('new-tab').onclick=()=>act('tab.new');$('tabs').onclick=e=>{const close=e.target.closest('[data-close-tab]');if(close)act('tab.close',{id:close.dataset.closeTab});else{const t=e.target.closest('[data-tab]');if(t)act('tab.select',{id:t.dataset.tab});}};
$('tabs').onkeydown=e=>{if(e.key==='Enter'||e.key===' ')e.target.closest('[data-tab]')?.click();};
document.querySelectorAll('[data-window]').forEach(b=>b.onclick=()=>act('window',{action:b.dataset.window}));
$('navigate').onsubmit=e=>{e.preventDefault();$('url').blur();act('navigate',{url:$('url').value});};
$('search-form').onsubmit=e=>{e.preventDefault();act('navigate',{url:$('search').value});};
$('back').onclick=()=>act('navigation',{action:'back'});$('forward').onclick=()=>act('navigation',{action:'forward'});$('reload').onclick=()=>act('navigation',{action:state.tabs.find(t=>t.id===state.active)?.loading?'stop':'reload'});$('retry').onclick=()=>act('navigation',{action:'reload'});
$('ai-toggle').onclick=()=>act('side',{open:!state.side});$('start-ai').onclick=()=>act('side',{open:true});$('ai-close').onclick=()=>act('side',{open:false});
$('settings-toggle').onclick=()=>state.settingsOpen?act('settings',{open:false}):openSettings();$('settings-close').onclick=()=>act('settings',{open:false});
document.querySelectorAll('[data-section]').forEach(b=>b.onclick=()=>{section=b.dataset.section;render();});document.querySelectorAll('[data-open]').forEach(b=>b.onclick=()=>act('navigate',{url:b.dataset.open}));
$('model-add').onclick=()=>editModel();$('mcp-add').onclick=()=>editMCP();$('mcp-type').onchange=mcpType;
document.querySelectorAll('[data-cancel]').forEach(b=>b.onclick=()=>{$(b.dataset.cancel).hidden=true;$(b.dataset.cancel).reset();});
$('model-form').onsubmit=async e=>{e.preventDefault();const id=$('model-id').value;const value={id,name:$('model-name').value,baseURL:$('model-base').value,model:$('model-name-id').value,contextWindow:Number($('model-context').value||DEFAULT_CONTEXT_WINDOW)};if($('model-key').value||!id)value.key=$('model-key').value;try{modelChoice=await call('model.save',{value});$('model-form').hidden=true;$('model-form').reset();toast('模型配置已保存');void refresh();}catch{}};
$('mcp-form').onsubmit=async e=>{e.preventDefault();try{const value={id:$('mcp-id').value,name:$('mcp-name').value,type:$('mcp-type').value,command:$('mcp-command').value,args:JSON.parse($('mcp-args').value||'[]'),url:$('mcp-url').value,enabled:$('mcp-enabled').checked};if($('mcp-secrets').value.trim())value.secrets=JSON.parse($('mcp-secrets').value);await call('mcp.save',{value});$('mcp-form').hidden=true;$('mcp-form').reset();toast('MCP 配置已保存');}catch(e){toast(e.message);}};
$('skill-import').onclick=()=>act('skill.import');
document.addEventListener('click',async e=>{const b=e.target.closest('button');if(!b)return;const d=b.dataset;
  if(b.hasAttribute('data-filesystem-choose')||b.hasAttribute('data-filesystem-open')){
    b.disabled=true;try{await call(b.hasAttribute('data-filesystem-choose')?'filesystem.choose':'filesystem.open');await refresh();}catch{}finally{b.disabled=false;}return;
  }
  if(d.modelEdit)editModel(d.modelEdit);if(d.mcpEdit)editMCP(d.mcpEdit);
  if(d.skillRead){try{const text=await call('skill.read',{id:d.skillRead});const preview=$('skill-preview-'+d.skillRead);preview.textContent=text;preview.hidden=!preview.hidden;}catch{}}
  for(const [key,method] of [['modelRemove','model.remove'],['skillRemove','skill.remove'],['mcpRemove','mcp.remove']])if(d[key])await act(method,{id:d[key]});
  for(const [key,method] of [['skillToggle','skill.toggle'],['mcpToggle','mcp.toggle']])if(d[key])await act(method,{id:d[key],enabled:d.enabled==='true'});
  if(d.modelTest||d.mcpTest){b.disabled=true;toast('正在测试连接…');try{const result=await call(d.modelTest?'model.test':'mcp.test',{id:d.modelTest||d.mcpTest});toast('连接成功'+(typeof result==='string'?'：'+result:''));}catch{}finally{b.disabled=false;}}
  if(d.chat){await selectChat(d.chat);modelChoice=currentChat?.modelId??'';showHistory(false);render();$('messages').scrollTop=$('messages').scrollHeight;}
  if(d.historyMenu){historyMenu=historyMenu===d.historyMenu?'':d.historyMenu;renderHistory();const row=[...document.querySelectorAll('[data-history-menu]')].find(b=>b.dataset.historyMenu===d.historyMenu);(row?.closest('.history-item').querySelector('[role="menuitem"]')??row)?.focus();}
  if(d.pinChat){try{await call('chat.pin',{id:d.pinChat,pinned:d.pinned==='true'});await resetHistory();}catch{}}
  if(d.deleteChat){const id=d.deleteChat;historyMenu='';renderHistory();const dialog=$('history-delete');dialog.returnValue='';dialog.showModal();dialog.addEventListener('close',async()=>{if(dialog.returnValue!=='delete')return;try{await call('chat.remove',{id});if(chatId===id){chatId='';currentChat=null;}await resetHistory();await refresh();}catch{}},{once:true});}
  if('historyMore' in d&&historyLoadingMode!=='more'&&historyCursor){try{await loadHistory('more');}catch{}}
  for(const [flag,key,arg] of [['messagesMore','messages','messageBefore'],['tracesMore','traces','traceBefore']])if(flag in d&&currentChat){const id=chatId,page=await call('chat.get',{id,[arg]:currentChat[key].nextCursor});if(currentChat?.id===id&&page){currentChat[key]={items:[...page[key].items,...currentChat[key].items].filter((v,i,a)=>a.findIndex(n=>n._id===v._id)===i),nextCursor:page[key].nextCursor};renderMessages();}}
  if(d.prompt){$('prompt').value=d.prompt;$('prompt').focus();renderComposer();}if('configure'in d)openSettings();
  if(d.permit&&state.permission)await act('permission',{id:state.permission.id,choice:d.permit});
});
// Markdown links are rendered as anchors; keep their navigation inside the browser.
document.addEventListener('click',e=>{const link=e.target.closest('a');if(link){e.preventDefault();if(/^https?:/.test(link.href))act('navigate',{url:link.href});}});
$('chat-new').onclick=async()=>{try{chatId=await call('chat.new');currentChat=null;modelChoice=state.settings.selectedModel;if(!$('history').hidden)showHistory(false);await refresh();}catch{}};
$('chat-history').onclick=()=>{showHistory(true);void resetHistory().catch(()=>{});};
$('history-back').onclick=()=>showHistory(false);
$('history-search').oninput=()=>{clearTimeout(historyTimer);historyQuery=$('history-search').value.trim();historyRevision++;historyExpanded=false;historyCursor=null;chatItems=[];historyMenu='';historyLoading=true;renderHistory();historyTimer=setTimeout(()=>void resetHistory().catch(()=>{}),200);};
document.addEventListener('click',e=>{if(historyMenu&&!e.target.closest('.history-item')){historyMenu='';renderHistory();}});
document.addEventListener('keydown',e=>{const menu=e.target.closest('.history-menu');if(menu&&['ArrowDown','ArrowUp','Home','End'].includes(e.key)){e.preventDefault();const items=[...menu.querySelectorAll('button:not(:disabled)')],index=items.indexOf(document.activeElement);items[e.key==='Home'?0:e.key==='End'?items.length-1:(index+(e.key==='ArrowDown'?1:-1)+items.length)%items.length]?.focus();}});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!$('history').hidden&&!$('history-delete').open){if(historyMenu){const id=historyMenu;historyMenu='';renderHistory();[...document.querySelectorAll('[data-history-menu]')].find(b=>b.dataset.historyMenu===id)?.focus();}else showHistory(false);}});
$('prompt').oninput=renderComposer;
$('chat-form').onsubmit=async e=>{e.preventDefault();try{await composer.send();}catch{}};
$('prompt').onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();$('chat-form').requestSubmit();}};
$('stop').onclick=async()=>{try{await composer.stop();}catch{}};
api.onEvent(event=>{if(event.type==='window-state'){windowRevision++;windowMaximized=!!event.maximized;if(state)state.window={maximized:windowMaximized};renderWindow();}else if(event.type==='error')toast(event.message);else if(event.type==='focus-address'){$('url').focus();$('url').select();}else if(event.type==='delta'){const chat=currentChat?.id===event.chatId?currentChat:null;const last=chat?.messages.items.at(-1);if(last?.role==='assistant'&&last._position===event.messageIndex){last.content=event.content;if(chatId===chat.id){const box=$('messages'),nodes=box.querySelectorAll('.message.assistant'),node=nodes.length?nodes[nodes.length-1]:null;if(node){const nearBottom=box.scrollHeight-box.scrollTop-box.clientHeight<100;node.innerHTML=markdown(last.content);if(nearBottom)box.scrollTop=box.scrollHeight;}else renderMessages();renderContextMeter();}}else void refresh();}else void refresh();});
await refresh();
if(state.development){
  const restored=await call('dev.restore');
  if(restored){
    $('prompt').value=typeof restored.draft==='string'?restored.draft:'';
    if(state.settings.models.some(m=>m.id===restored.modelId))modelChoice=restored.modelId;
    render();
  }
  await call('dev.ready');
}
