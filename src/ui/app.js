import {escapeHTML as esc} from './html.js';
import { marked } from './vendor/marked.esm.js';
import DOMPurify from './vendor/purify.es.mjs';
import {icon,mountIcons} from './icons.js';
import {createComposer} from './composer.js';
import {createModelPicker} from './model-picker.js';
import {createApprovalPicker} from './approval-picker.js';
import {createModeIndicator,normalizeExecMode,modeCommand} from './mode-picker.js';
import {createToolsView} from './tools-view.js';
import {bindDropdown} from './dropdown.js';
import {createNameEditor,createRecordMenu} from './browser-controls.js';
import {builtinSkillStatus,skillQuery} from './skill-picker.js';
import {createSlashPicker} from './slash-picker.js';
import {createTabPicker,MAX_SHARED_TABS,tabOrigin} from './tab-picker.js';
import {createCredentialEditor} from './credential-editor.js';
import {createResponseTimer} from './response-timing.js';
import {createMessageProcess,mergeLinkedTraces} from './message-process.js';
import {createTurnView} from './turn-view.js';
import {currentModelPhase,recentToolActivity,toolOperation,traceStatus} from './activity-view.js';
import {createChatImages} from './chat-images.js';
import {patchTodoPanel} from './task-panels.js';
mountIcons();
const api=window.agentBrowser,$=id=>document.getElementById(id);
const isAiFloat=new URLSearchParams(location.search).get('mode')==='ai-float';
if(isAiFloat){document.body.classList.add('ai-float');document.title='AI 助手';}
const toolsView=createToolsView($('section-tools'));
let currentChat=null,chatItems=[],historyCursor=null,historyExpanded=false;
let historyQuery='',historyRevision=0,historyRequest=0,historyTimer,historyMenu='',historyLoading=false,historyLoadingMode='',lastHistoryHTML='';
let historyBatchMode=false,historySelected=new Set(),historyDeletePending=false;
const pinIcon=icon('pin');
function formatDayLabel(ts){
  const date=new Date(ts||0),today=new Date();today.setHours(0,0,0,0);
  const yesterday=new Date(today);yesterday.setDate(yesterday.getDate()-1);
  if(date>=today)return '今天';if(date>=yesterday)return '昨天';
  return `${date.getFullYear()}年${date.getMonth()+1}月${date.getDate()}日`;
}
function historyGroup(chat){
  return chat.pinned?'置顶':formatDayLabel(chat.updated);
}
function renderHistory(){
  const sorted=[...chatItems].sort((a,b)=>Number(b.pinned)-Number(a.pinned)||(b.updated??0)-(a.updated??0)||(a.id<b.id?1:a.id>b.id?-1:0));
  const activeRuns=state?.runs??(state?.running?[state.running]:[]);
  const runningIds=new Set(activeRuns.map(r=>r.chatId).filter(Boolean));
  const selectable=sorted.filter(c=>!runningIds.has(c.id));
  for(const id of [...historySelected])if(!selectable.some(c=>c.id===id))historySelected.delete(id);
  $('history-batch').hidden=historyBatchMode;
  $('history-batch').disabled=!sorted.length;
  $('history-batch-bar').hidden=!historyBatchMode;
  $('history-select-all').disabled=!selectable.length;
  $('history-select-all').checked=selectable.length>0&&selectable.every(c=>historySelected.has(c.id));
  $('history-selected-count').textContent=`已选 ${historySelected.size} 项`;
  $('history-delete-selected').disabled=!historySelected.size;
  $('history-delete-all').disabled=(!sorted.length&&!(historyBatchMode&&historyQuery))||historyLoading||runningIds.size>0;
  $('history-delete-all').textContent=state?.incognito?'清空此无痕窗口的历史对话':'清空当前身份的历史对话';
  let group='';
  let html=sorted.map(c=>{
    const next=historyGroup(c),heading=next!==group?`<h3 class="history-group">${esc(next)}</h3>`:'';group=next;
    const isRunning=runningIds.has(c.id);
    if(historyBatchMode){
      const checked=historySelected.has(c.id);
      return `${heading}<div class="history-item ${checked?'selected':''}"><input class="history-check" type="checkbox" data-check-chat="${esc(c.id)}" ${checked?'checked':''} ${isRunning?'disabled title="请先停止任务"':''} aria-label="选择 ${esc(c.title)}"><button class="history-title" data-toggle-chat="${esc(c.id)}" title="${esc(c.title)}" ${isRunning?'disabled':''}>${esc(c.title)}</button></div>`;
    }
    return `${heading}<div class="history-item ${c.id===chatId?'selected':''} ${c.pinned?'pinned':''} ${historyMenu===c.id?'menu-open':''}"><button class="history-title" data-chat="${esc(c.id)}" title="${esc(c.title)}" ${c.id===chatId?'aria-current="true"':''}>${esc(c.title)}</button><div class="history-actions"><button data-pin-chat="${esc(c.id)}" data-pinned="${!c.pinned}" title="${c.pinned?'取消置顶':'置顶'}" aria-label="${c.pinned?'取消置顶':'置顶'}">${pinIcon}</button><button data-history-menu="${esc(c.id)}" aria-label="更多操作" aria-haspopup="menu" aria-expanded="${historyMenu===c.id}">${icon('more')}</button></div>${historyMenu===c.id?`<div class="history-menu" role="menu"><button role="menuitem" data-pin-chat="${esc(c.id)}" data-pinned="${!c.pinned}">${c.pinned?'取消置顶':'置顶'}</button><button role="menuitem" class="danger" data-delete-chat="${esc(c.id)}" ${isRunning?'disabled title="请先停止任务"':''}>删除对话</button></div>`:''}</div>`;
  }).join('')||`<p class="history-empty">${historyLoading?'正在加载…':historyQuery?'未找到匹配对话':'暂无历史对话'}</p>`;
  if(historyCursor)html+=`<button class="history-more" data-history-more ${historyLoading&&historyLoadingMode!=='refresh'?'disabled':''}>${historyLoading&&historyLoadingMode==='more'?'正在加载…':'加载更多'}</button>`;
  if(html===lastHistoryHTML)return;
  lastHistoryHTML=html;
  $('history-list').innerHTML=html;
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
  if(open){modelPicker.close(false);approvalPicker.close(false);slashPicker.close();}
  else{historyBatchMode=false;historySelected.clear();}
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
function contextUsage(){
  const model=state?.settings?.models?.find(m=>m.id===modelChoice);
  const limit=model?.contextWindow||DEFAULT_CONTEXT_WINDOW;
  const used=estimateChatTokens(currentChat);
  const ratio=Math.min(1,Math.max(0,used/limit));
  const pct=Math.round(ratio*100);
  return {used,limit,ratio,pct};
}
function renderContextMeter(){
  const {used,limit,ratio,pct}=contextUsage();
  $('context-ring-fill').style.strokeDashoffset=(CONTEXT_RING_C*(1-ratio)).toFixed(2);
  $('context-percent').textContent=`${pct}%`;
  $('context-meter').dataset.level=pct>=85?'high':pct>=65?'warn':'ok';
  $('context-meter').title=`上下文约 ${formatTokens(used)} / ${formatTokens(limit)} tokens (${pct}%)${currentChat?.context?.compacted||currentChat?.compact?.summary?' · 已压缩':''} · 发送 /compact 可压缩`;
}
let state,chatId='',section='models',modelChoice='',execMode=normalizeExecMode(localStorage.getItem('dv.execMode')),toastTimer,refreshPromise=null,refreshAgain=false;
const DEFAULT_SIDE_WIDTH=480,MIN_SIDE_WIDTH=340,MAX_SIDE_WIDTH=840,MIN_WORKSPACE_WIDTH=320,SASH_WIDTH=3,SIDE_WIDTH_KEY='dv.sideWidth.v2';
const clampSideWidth=width=>{
  const raw=Number.isFinite(width)?Math.round(width):DEFAULT_SIDE_WIDTH;
  const maxWidth=Math.min(MAX_SIDE_WIDTH,Math.max(MIN_SIDE_WIDTH,window.innerWidth-MIN_WORKSPACE_WIDTH-SASH_WIDTH));
  return Math.max(MIN_SIDE_WIDTH,Math.min(maxWidth,raw));
};
const readSavedSideWidth=()=>{
  const raw=Number(localStorage.getItem(SIDE_WIDTH_KEY));
  return Number.isFinite(raw)&&raw>=MIN_SIDE_WIDTH?raw:DEFAULT_SIDE_WIDTH;
};
let sideWidth=readSavedSideWidth(),sideDragging=false;
function applySideWidth(width,{sync=false,commit=false,save=false}={}){
  if(isAiFloat)return;
  const clamped=clampSideWidth(width);
  document.documentElement.style.setProperty('--ai-panel-width',`${clamped}px`);
  if(save){sideWidth=clamped;localStorage.setItem(SIDE_WIDTH_KEY,String(clamped));}
  if(sync)void act('side.resize',{width:clamped,commit});
  return clamped;
}
if(!isAiFloat)applySideWidth(sideWidth);
let compacting=false;
async function compactContext(){
  if(compacting||runningChat()){const msg='请等待当前任务结束后再压缩';toast(msg);throw new Error(msg);}
  if(!chatId){const msg='没有可压缩的对话';toast(msg);throw new Error(msg);}
  compacting=true;renderComposer();
  try{
    await call('chat.compact',{chatId,modelId:modelChoice});
    await refresh();toast('上下文已压缩，原始聊天记录已保留');
  }finally{compacting=false;renderComposer();}
}
let windowMaximized=false,windowRevision=0,controlRevision=0;
const messageBox=$('messages');
const runningChat=()=>{
  const runs=state?.runs??(state?.running?[state.running]:[]);
  return runs.find(run=>run?.chatId===chatId&&!['succeeded','failed','cancelled','interrupted'].includes(run.status))??null;
};
const todoPanel=$('todo-panel');
let todoRunId,todoCollapsed=false;
function renderTodoPanel(run){
  if(todoRunId!==run?.runId){
    todoRunId=run?.runId;
    todoCollapsed=false;
  }
  patchTodoPanel(todoPanel,{run,collapsed:todoCollapsed});
}
const isAtBottom=()=>messageBox.scrollHeight-messageBox.scrollTop-messageBox.clientHeight<=2;
let followBottom=true,lastScrollTop=messageBox.scrollTop,messageFrame=null,selectionRevision=0;
let streamRun=null,streamRevision=0;
function readMessageScroll(){
  if(!messageBox.clientHeight)return;
  const top=messageBox.scrollTop;
  if(top!==lastScrollTop)followBottom=isAtBottom();
  lastScrollTop=top;
}
function scrollMessagesToBottom(){
  followBottom=true;
  lastScrollTop=messageBox.scrollTop;
  scheduleMessages();
}
function scheduleMessages(){
  if(messageFrame!==null)return;
  messageFrame=requestAnimationFrame(()=>{
    messageFrame=null;
    readMessageScroll();
    const anchor=!followBottom?[...messageList.children].find(node=>node.getBoundingClientRect().bottom>messageBox.getBoundingClientRect().top):null;
    const anchorTop=anchor?.getBoundingClientRect().top;
    renderMessages();
    if(anchor?.isConnected&&!followBottom){
      messageBox.scrollTop+=anchor.getBoundingClientRect().top-anchorTop;
    }
    if(followBottom&&messageBox.clientHeight&&!isAtBottom())messageBox.scrollTop=messageBox.scrollHeight;
    if(messageBox.clientHeight)lastScrollTop=messageBox.scrollTop;
  });
}
messageBox.addEventListener('scroll',readMessageScroll,{passive:true});
messageBox.addEventListener('toggle',scheduleMessages,true);
new ResizeObserver(scheduleMessages).observe(messageBox);
function showChat(id){
  if(chatId===id)return;
  chatId=id;
  currentChat=null;
  sharedTabs=[];
  selectionRevision++;
  streamRun=null;
  if(messageFrame!==null)cancelAnimationFrame(messageFrame);
  messageFrame=null;
  lastScrollTop=messageBox.scrollTop;
  scrollMessagesToBottom();
}
const modelPicker=createModelPicker({button:$('chat-model'),menu:$('model-menu'),
  select:id=>{modelChoice=id;renderComposer();},configure:()=>openSettings()});
const approvalPicker=createApprovalPicker({button:$('chat-approval'),menu:$('approval-menu'),
  select:async mode=>{await call('approval.mode',{mode});await syncComposerState();}});
function selectExecMode(mode){
  if(runningChat()||compacting||composer.phase()==='submitting')return;
  execMode=normalizeExecMode(mode);localStorage.setItem('dv.execMode',execMode);renderComposer();
}
const modePicker=createModeIndicator({button:$('chat-mode'),open:()=>slashPicker.show('mode')});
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
async function syncComposerState(){
  await refresh();
}
let selectedSkill=null;
let sharedTabs=[];
let lastSharedProfileId='';
function renderSharedTabs(){
  const chips=$('shared-tabs-chips'),addBtn=$('add-shared-tab');
  if(!chips||!addBtn)return;
  const nodes=sharedTabs.map(tab=>{
    const chip=document.createElement('span');
    chip.className='shared-tab-chip';
    chip.title=`${tab.title} (${tab.origin})`;
    const sym=document.createElement('span');
    sym.className='shared-tab-chip-icon';
    if(tab.favicon){
      const img=document.createElement('img');
      img.src=tab.favicon;img.alt='';
      img.onerror=()=>{sym.innerHTML=icon('globe');};
      sym.append(img);
    }else{
      sym.innerHTML=icon('globe');
    }
    const title=document.createElement('span');
    title.className='shared-tab-chip-title';
    title.textContent=tab.title;
    const rm=document.createElement('button');
    rm.type='button';
    rm.className='shared-tab-chip-remove';
    rm.setAttribute('aria-label',`取消共享 ${tab.title}`);
    rm.innerHTML=icon('close');
    rm.onclick=()=>{sharedTabs=sharedTabs.filter(t=>t.id!==tab.id);renderComposer();$('prompt').focus();};
    chip.append(sym,title,rm);
    return chip;
  });
  chips.replaceChildren(...nodes);
  addBtn.disabled=!state?.side||state.settingsOpen||sharedTabs.length>=MAX_SHARED_TABS;
}
function reconcileSharedTabs(){
  if(!state)return;
  const profileId=String(state.activeProfileId??state.profile?.id??'');
  if(lastSharedProfileId&&profileId&&lastSharedProfileId!==profileId&&sharedTabs.length){
    sharedTabs=[];
    toast('已切换身份，共享标签页授权已清除');
  }
  if(profileId)lastSharedProfileId=profileId;
  if(!sharedTabs.length||!Array.isArray(state.tabs))return;
  let invalidated=false;
  const next=[];
  for(const item of sharedTabs){
    const live=state.tabs.find(t=>t.id===item.id&&!t.hidden);
    if(!live||live.id===state.active||tabOrigin(live.url)!==item.origin){
      invalidated=true;
      continue;
    }
    next.push({...item,title:String(live.title||live.url||item.title).trim(),favicon:live.favicon||item.favicon});
  }
  sharedTabs=next;
  if(invalidated)toast('部分共享标签页已关闭或跳转，授权已自动失效');
}
const tabPicker=createTabPicker({
  input:$('prompt'),popup:$('tab-popup'),list:$('tab-options'),notice:$('tab-search-status'),trigger:$('add-shared-tab'),
  getTabs:()=>(state?.side&&!state.settingsOpen&&$('history').hidden&&Array.isArray(state.tabs))?state.tabs:null,
  getActiveTabId:()=>state?.active??'',
  getSharedIds:()=>sharedTabs.map(t=>t.id),
  onSelect:(item,mention)=>{
    if(mention&&mention.start!==null&&mention.end!==null){
      const raw=$('prompt').value;
      const before=raw.slice(0,mention.start).replace(/[ \t]+$/,'');
      const after=raw.slice(mention.end).replace(/^[ \t]+/,'');
      const joined=before&&after?`${before} ${after}`:`${before}${after}`;
      $('prompt').value=joined;
      const cursor=before.length+(before&&after?1:0);
      $('prompt').setSelectionRange(cursor,cursor);
    }
    const exists=sharedTabs.some(t=>t.id===item.id);
    if(exists){
      sharedTabs=sharedTabs.filter(t=>t.id!==item.id);
    }else if(sharedTabs.length<MAX_SHARED_TABS){
      sharedTabs=[...sharedTabs,{id:item.id,title:item.title,origin:item.origin,favicon:item.favicon}];
    }
    renderComposer();
  },
  onVisibilityChange:renderComposer,
});
const slashPicker=createSlashPicker({
  input:$('prompt'),popup:$('skill-popup'),list:$('skill-options'),notice:$('skill-search-status'),
  getSettings:()=>state?.side&&!state.settingsOpen&&$('history').hidden?{...state.settings,builtinSkills:state.builtinSkills}:null,
  getState:()=>({mode:execMode,busy:!!runningChat()||compacting||composer.phase()==='submitting',contextPercent:contextUsage().pct}),
  onSelect:item=>{
    if(item.kind==='mode'){
      if(skillQuery($('prompt').value,$('prompt').selectionStart,$('prompt').selectionEnd)!==null)$('prompt').value='';
      selectExecMode(item.id);return;
    }
    if(item.kind==='command'){
      $('prompt').value=item.command;renderComposer();
      void composer.send().catch(()=>{});return;
    }
    selectedSkill={id:item.id,command:item.command,label:item.command??`/${item.name}`};
    $('prompt').value='';
    renderComposer();
  },
  onVisibilityChange:renderComposer,
});
const composer=createComposer({
  status:()=>({ready:state?.backend?.status==='ready'&&!compacting&&!chatImages.busy(),running:!!runningChat(),hasModel:!!modelChoice}),
  hasAttachments:()=>chatImages.ids().length>0,
  getText:()=>$('prompt').value,setText:text=>{$('prompt').value=text;},
  getFallbackText:()=>selectedSkill?.command??'',
  configure:()=>{openSettings();toast('请先添加模型连接');},changed:renderComposer,
  submit:async text=>{
    if(text.trim()==='/compact'){if(chatImages.ids().length){const msg='压缩命令不能附带图片，请移除图片后重试';toast(msg);throw new Error(msg);}await compactContext();return;}
    const skill=selectedSkill,draft=$('prompt').value;
    const modelId=modelChoice,attachmentIds=chatImages.ids();
    if(chatId)scrollMessagesToBottom();
    const sent=await call('chat.send',{...(chatId?{chatId}:{}),text,modelId,mode:execMode,attachmentIds,...(skill?{skillId:skill.id}:{}),...(sharedTabs.length?{sharedTabIds:sharedTabs.map(t=>t.id)}:{})});
    const target=sent?.chatId||chatId;
    if(target&&chatId!==target)showChat(target);
    if(target)chatImages.consume(target,attachmentIds);
    if(selectedSkill===skill&&$('prompt').value===draft)selectedSkill=null;
    await syncComposerState();
  },
  stop:async()=>{const run=runningChat();await call('chat.stop',{tabId:state?.active,runId:run?.runId});await syncComposerState();}
});
const chatImages=createChatImages({input:$('prompt'),call,getChat:()=>chatId,
  ensureChat:async()=>{if(chatId)return chatId;const id=await call('chat.new');showChat(id);await refresh();return id;},
  changed:renderComposer,error:toast});
function renderComposer(){
  const phase=composer.phase(),stopping=phase==='stopping',working=phase==='submitting'||stopping;
  const showStop=phase==='running'||stopping,button=$(showStop?'stop':'send');
  $('send').hidden=showStop;$('stop').hidden=!showStop;
  $('send').disabled=phase!=='ready'||slashPicker.isOpen()||tabPicker.isOpen();$('stop').disabled=stopping||state?.backend?.status!=='ready';
  $('selected-skill').hidden=!selectedSkill;
  $('selected-skill-name').textContent=selectedSkill?.label??'';
  if(state){
    reconcileSharedTabs();
    approvalPicker.render(state.settings.approvalMode??'approval');
    modePicker.render(execMode,!!runningChat()||compacting||phase==='submitting');
    modelPicker.render(state.settings.models,modelChoice,!!runningChat()||compacting||phase==='submitting'||state.backend?.status!=='ready');
    if(!state.side||state.settingsOpen){modelPicker.close(false);approvalPicker.close(false);slashPicker.close();tabPicker.close();}
  }
  renderSharedTabs();
  renderContextMeter();
  chatImages.render();
  const label=phase==='submitting'?'正在发送':stopping?'正在停止':showStop?'停止生成':phase==='offline'?'AI 后端未就绪':phase==='empty'?'输入消息后发送':'发送消息';
  button.dataset.phase=phase;button.title=label;button.setAttribute('aria-label',label);button.setAttribute('aria-busy',String(working));
  button.innerHTML=icon(working?'loading':showStop?'stop':'send',working?'icon-spin':'');
  scheduleMessages();
}
function markdown(text){return DOMPurify.sanitize(marked.parse(text??'',{breaks:true}),{FORBID_TAGS:['img','iframe','style','form','input','button'],FORBID_ATTR:['style']});}
let currentTabId='';
const tabDrafts=new Map();
async function refresh(){
  if(refreshPromise){refreshAgain=true;return refreshPromise;}
  refreshPromise=(async()=>{
    do{
      refreshAgain=false;
      try{
        const revision=windowRevision,controls=controlRevision,deltaRevision=streamRevision,nextState=await api.invoke('state');
        if(revision===windowRevision)windowMaximized=!!nextState.window?.maximized;
        else nextState.window={maximized:windowMaximized};
        // History rendering also runs when its request finishes.
        const historyProfileChanged=state&&state.profile?.id!==nextState.profile?.id;
        state??=nextState;
        if(nextState.active&&nextState.active!==currentTabId){
          if(currentTabId)tabDrafts.set(currentTabId,$('prompt').value);
          currentTabId=nextState.active;
          $('prompt').value=tabDrafts.get(currentTabId)??'';
          const liveIds=new Set((nextState.tabs??[]).map(t=>t.id));
          for(const id of tabDrafts.keys())if(!liveIds.has(id))tabDrafts.delete(id);
          showChat(nextState.activeTabChatId||'');
        }else if(!chatId&&nextState.activeTabChatId){
          showChat(nextState.activeTabChatId);
        }
        if(historyProfileChanged){
          clearTimeout(historyTimer);
          historySelected.clear();historyBatchMode=false;historyQuery='';$('history-search').value='';
          await resetHistory();
        }else await loadHistory();
        let requestedChat=chatId,selection=selectionRevision,detail=requestedChat?await api.invoke('chat.get',{id:requestedChat}):null;
        if(selection!==selectionRevision){refreshAgain=true;continue;}
        if(!detail&&requestedChat&&requestedChat!==nextState.activeTabChatId){
          showChat(nextState.activeTabChatId||'');
          requestedChat=chatId;selection=selectionRevision;
          detail=requestedChat?await api.invoke('chat.get',{id:requestedChat}):null;
          if(selection!==selectionRevision){refreshAgain=true;continue;}
        }
        if(controls!==controlRevision){refreshAgain=true;continue;}
        if(detail&&currentChat?.id===detail.id){
          detail.turnRuns=mergeLinkedTraces((currentChat.turnRuns??[]).map(r=>({...r,id:r.runId})),(detail.turnRuns??[]).map(r=>({...r,id:r.runId})));
          detail.linkedTraces=mergeLinkedTraces(currentChat.linkedTraces,detail.linkedTraces);
          for(const key of ['messages','traces']){const latest=detail[key];latest.items=[...currentChat[key].items.filter(v=>!latest.items.some(n=>n._position===v._position)),...latest.items].sort((a,b)=>a._position-b._position);latest.nextCursor=currentChat[key].nextCursor==null?null:Math.min(currentChat[key].nextCursor,latest.nextCursor??Infinity);if(!Number.isFinite(latest.nextCursor))latest.nextCursor=null;}
        }
        if(revision!==windowRevision)nextState.window={maximized:windowMaximized};
        state=nextState;
        if(streamRun&&!runningChat()&&deltaRevision===streamRevision&&!detail?.streaming)streamRun=null;
        currentChat=detail;render();
      }catch(error){toast(error.message);}
    }while(refreshAgain);
  })().finally(()=>{refreshPromise=null;});
  return refreshPromise;
}
async function selectChat(id){showChat(id);await call('chat.select',{id});await refresh();}
function render(){
  renderWindow();
  $('sandbox-ready-note').hidden=state.sandboxPreparation?.available!==true;
  const ready=state.backend?.status==='ready';
  backendNotice.hidden=ready;$('backend-message').textContent=state.backend?.message||'AI 后端正在启动…';
  $('backend-reconnect').hidden=!['failed','stopped'].includes(state.backend?.status);
  for(const id of ['prompt','skill-import'])$(id).disabled=!ready;
  const active=state.tabs.find(t=>t.id===state.active);
  const internalIcon=u=>u==='dv://bookmarks'?'star':u==='dv://history'?'history':u==='dv://passwords'?'shield':u?.startsWith('dv://settings')?'settings':'';
  $('tabs').innerHTML=state.tabs.map(t=>{
    const sys=internalIcon(t.url);
    const glyph=t.loading?icon('loading','icon-spin'):sys?icon(sys):t.favicon?`<img class="tab-favicon" src="${esc(t.favicon)}" alt="">`:icon('globe');
    const tabRun=(state.runs??(state.running?[state.running]:[])).find(r=>r.tabId===t.id||r.runId===t.ownerRunId);
    const tabWaiting=(state.pendingPermissions??[]).some(p=>p.tabId===t.id);
    const aiDot=tabRun?`<span class="tab-ai-dot${tabWaiting?' waiting':''}" title="${tabWaiting?'AI 等待确认授权':'AI 任务执行中'}"></span>`:'';
    return `<div class="tab ${t.id===state.active?'active':''}" role="tab" tabindex="0" aria-selected="${t.id===state.active}" data-tab="${esc(t.id)}"><span class="tab-glyph">${glyph}</span><span class="tab-title">${esc(t.title)}</span>${aiDot}<button class="tab-close" data-close-tab="${esc(t.id)}" aria-label="关闭标签页">${icon('close')}</button></div>`;
  }).join('');
  if(document.activeElement!==$('url'))$('url').value=active?.url??'';
  const isInternal=!!active?.url?.startsWith('dv://');
  const siteIcon=$('site-icon');
  if(siteIcon){
    const insecure=!isInternal&&!!active?.insecure;
    siteIcon.classList.toggle('insecure',insecure);
    siteIcon.innerHTML=icon(insecure?'shieldAlert':'globe');
    siteIcon.title=insecure?'连接不安全（已忽略证书警告）':'';
  }
  const pageKind=active?.url==='dv://bookmarks'?'bookmarks':active?.url==='dv://history'?'history':active?.url==='dv://passwords'?'passwords':isInternal?'settings':'';
  if(pageKind==='settings'){
    const mapped=active.url.startsWith('dv://settings/')?active.url.slice('dv://settings/'.length):section;
    section=['models','skills','mcp','tools','browser','autofill','downloads','profiles'].includes(mapped)?mapped:'models';
  }
  $('bookmark-toggle').hidden=!active?.url||isInternal;
  $('bookmark-toggle').classList.toggle('active',!!state.bookmarked);
  $('bookmark-toggle').title=state.bookmarked?'编辑书签 (Ctrl+D)':'收藏此页 (Ctrl+D)';
  $('back').disabled=!active?.back;$('forward').disabled=!active?.forward;$('reload').disabled=isInternal;$('reload').innerHTML=icon(active?.loading?'close':'reload');$('reload').title=active?.loading?'\u505c\u6b62\u52a0\u8f7d':'\u5237\u65b0';$('reload').setAttribute('aria-label',$('reload').title);
  const showAssistant=isAiFloat||state.side;
  document.body.classList.toggle('side',!isAiFloat&&showAssistant);$('ai-panel').hidden=!showAssistant;$('ai-toggle').classList.toggle('active',showAssistant||!!state.aiFloating);
  $('ai-toggle').hidden=false;
  $('ai-float-pin').hidden=!isAiFloat;
  $('ai-float-pin').classList.toggle('active',!!state.aiFloatPinned);
  $('ai-float-pin').title=state.aiFloatPinned?'取消置顶':'窗口置顶';
  $('ai-float-pin').setAttribute('aria-label',$('ai-float-pin').title);
  $('ai-popout').innerHTML=icon(isAiFloat?'dockSide':'external');
  $('ai-popout').title=isAiFloat?'停靠回侧边栏':'悬浮弹出';
  $('ai-popout').setAttribute('aria-label',$('ai-popout').title);
  $('ai-close').innerHTML=icon('close');
  $('ai-close').title=isAiFloat?'关闭悬浮窗':'关闭';
  $('ai-close').setAttribute('aria-label',$('ai-close').title);
  $('new-page').hidden=!!active?.url||isInternal;
  const hasCertError=!isInternal&&!!active?.certError;
  $('page-error').hidden=!active?.error||isInternal;
  $('network-error-view').hidden=hasCertError;
  $('cert-error-view').hidden=!hasCertError;
  if(hasCertError){
    const cert=active.certError;
    const host=cert.host||active.url||'该站点';
    const nextCertKey=`${active.id}:${cert.url}:${cert.error}`;
    if(nextCertKey!==certErrorKey){
      certErrorKey=nextCertKey;
      $('cert-details').hidden=true;
      $('cert-advanced').setAttribute('aria-expanded','false');
    }
    $('cert-error-lead').textContent=`攻击者可能会试图从 ${host} 窃取您的信息（例如：密码、通讯内容或信用卡信息）。`;
    $('cert-error-code').textContent=`NET::${cert.error||'ERR_CERT_INVALID'}`;
    $('cert-error-explain').textContent=`此服务器无法证明它是 ${host}；其安全证书不被您的设备信任（${cert.error||'ERR_CERT_INVALID'}）。这可能是因为配置有误，或者有人拦截了您的连接。`;
    const metaRows=[];
    if(cert.subjectName)metaRows.push(['颁发给',cert.subjectName]);
    if(cert.issuerName)metaRows.push(['颁发者',cert.issuerName]);
    if(cert.validExpiry)metaRows.push(['过期时间',new Date(cert.validExpiry*1000).toLocaleString()]);
    if(cert.fingerprint)metaRows.push(['指纹',cert.fingerprint]);
    $('cert-meta').innerHTML=metaRows.map(([k,v])=>`<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>`).join('');
    $('cert-meta').hidden=metaRows.length===0;
    $('cert-proceed').textContent=`继续前往 ${host}（不安全）`;
  }else{
    certErrorKey='';
    $('page-error-text').textContent=active?.error??'';
  }
  const enteredBookmarks=pageKind==='bookmarks'&&$('bookmarks-page').hidden;
  const enteredHistory=pageKind==='history'&&$('history-page').hidden;
  const enteredPasswords=pageKind==='passwords'&&$('passwords-page').hidden;
  $('settings-page').hidden=pageKind!=='settings';
  $('bookmarks-page').hidden=pageKind!=='bookmarks';
  $('history-page').hidden=pageKind!=='history';
  $('passwords-page').hidden=pageKind!=='passwords';
  syncBrowserControls(pageKind);
  if(pageKind!=='settings')closeCredentialEditors();
  if(enteredBookmarks)void loadBookmarks();
  if(enteredHistory)void loadBrowserHistory();
  if(enteredPasswords)void loadPasswords();
  for(const id of ['models','skills','mcp','tools','browser','autofill','downloads','profiles'])$('section-'+id).hidden=id!==section;
  document.querySelectorAll('[data-section]').forEach(e=>e.classList.toggle('selected',e.dataset.section===section));
  const isIncognitoWin=!!state.incognito||new URLSearchParams(location.search).get('incognito')==='1';
  document.body.classList.toggle('incognito-window',isIncognitoWin);
  const onboarding=$('profile-onboarding');
  if(onboarding){
    const show=state.needsProfileOnboarding&&!isAiFloat&&!isIncognitoWin;
    if(show&&!onboarding.open)onboarding.showModal();
    if(!show&&onboarding.open)onboarding.close();
  }
  const pBtn=$('profile-toggle'),pDot=$('profile-dot'),pLabel=$('profile-label');
  if(pBtn&&pDot&&pLabel){
    pBtn.classList.toggle('incognito',isIncognitoWin);
    pDot.style.background=isIncognitoWin?'#9aa0a6':(state.profile?.avatarColor||'#2f6f4e');
    pLabel.textContent=isIncognitoWin?'无痕模式':(state.profile?.name||'本地身份');
  }
  renderSearchEngine(state.browserPrefs);
  renderAutofillAndDownloadPrefs(state.browserPrefs);
  if(pageKind==='settings'&&section==='autofill')void refreshAutofillCount();
  if(pageKind!=='settings'||section!=='browser')searchEnginePicker.close();
  renderProfiles();
  renderConfigs();
  const chat=currentChat;
  if(!state.settings.models.some(m=>m.id===modelChoice))modelChoice=state.settings.models.some(m=>m.id===chat?.modelId)?chat.modelId:state.settings.selectedModel;
  renderHistory();
  scheduleMessages();
  if(slashPicker.isOpen())slashPicker.update();
  const activeRun=runningChat(),busy=!!activeRun;renderComposer();
  renderDownloads();
  $('task-status').textContent=busy?`执行中 · ${state.tabs.find(t=>t.id===activeRun.tabId)?.title??'目标标签'}`:'以当前标签页为任务起点';
  const handoffBtn=$('user-handoff-btn');
  if(handoffBtn){
    const canHandoff=busy&&Boolean(activeRun.browserVisibleActive)&&activeRun.status!=='waiting_user'&&activeRun.status!=='waiting_permission';
    handoffBtn.hidden=!canHandoff;
    handoffBtn.disabled=Boolean(activeRun?.handoffQueued);
    handoffBtn.textContent=activeRun?.handoffQueued?'将在当前步后接管':'主动接管';
  }
  const rawPerm=state.permission;
  const permission=rawPerm&&(rawPerm.chatId?rawPerm.chatId===chatId:rawPerm.tabId===state.active)?rawPerm:null;
  $('permission').hidden=!permission;
  const permTitle=$('permission').querySelector('strong');
  if(permTitle)permTitle.textContent=permission?.critical?'请确认关键外部操作':'允许助手执行此操作？';
  const permSessionBtn=$('permission').querySelector('[data-permit="session"]');
  if(permSessionBtn)permSessionBtn.hidden=Boolean(permission?.critical);
  const permTabTitle=permission?.tabId&&permission.tabId!==state.active?state.tabs.find(t=>t.id===permission.tabId)?.title:'';
  $('permission-detail').textContent=permission?(permTabTitle?`[来自后台标签页: ${permTabTitle}]\n${permission.detail??''}`:(permission.detail??'')):'';
  renderInteractionCard(permission?null:activeRun);
}
messageBox.innerHTML=`<div class="welcome"><div class="welcome-icon">${icon('sparkle')}</div><h2>你好，今天想探索什么？</h2><p>我可以和你聊聊，也可以阅读网页、<br>查找信息，或帮你完成页面上的操作。</p><button class="suggestion" data-prompt="总结当前网页的主要内容">总结当前网页<span>${icon('external')}</span></button><button class="suggestion" data-prompt="告诉我你能帮我做什么">看看你能做什么<span>${icon('external')}</span></button><button class="suggestion" data-configure>连接模型，开始对话<span>${icon('plus')}</span></button></div>
  <button data-messages-more hidden>加载更早消息</button><button data-traces-more hidden>加载更早执行记录</button>
  <div class="message-list"></div>`;
const welcome=messageBox.querySelector('.welcome'),messageList=messageBox.querySelector('.message-list');
const moreMessages=messageBox.querySelector('[data-messages-more]');
let renderedChatId,renderedInteractionId='',interactionWizard=null;
function saveWizardStep(card){
  if(!interactionWizard||!card)return;
  const block=card.querySelector('.interaction-question-block');
  if(!block)return;
  const entry=interactionWizard.answers[interactionWizard.step];
  if(!entry)return;
  entry.selectedIds=[...block.querySelectorAll('input[type="radio"]:checked, input[type="checkbox"]:checked')].map(el=>el.value);
  entry.customText=block.querySelector('.interaction-custom')?.value??'';
}
function isWizardAnswerFilled(ans){
  return Boolean(ans&&((ans.selectedIds&&ans.selectedIds.length)||(ans.customText&&ans.customText.trim())));
}
function renderAskUserStep(card,highlightIncomplete=false){
  if(!interactionWizard||!card)return;
  const {id,step,questions,answers}=interactionWizard;
  const q=questions[step];
  const ans=answers[step]||{questionId:String(q.id||`q_${step+1}`),selectedIds:[],customText:''};
  const selectedSet=new Set(ans.selectedIds||[]);
  const qid=String(q.id||`q_${step+1}`);
  const type=q.multiSelect?'checkbox':'radio';
  const inputName=`ask-user-opt-${qid}`;
  const headerText=q.header?(questions.length>1?`${step+1}. ${q.header}`:q.header):(questions.length>1?`问题 ${step+1}`:'');
  const headerHtml=headerText?`<div class="interaction-q-header">${esc(headerText)}</div>`:'';
  const optionsHtml=(q.options??[]).map(opt=>`<label class="interaction-opt"><input type="${type}" name="${esc(inputName)}" value="${esc(opt.id)}"${selectedSet.has(String(opt.id))?' checked':''}><span><span>${esc(opt.label)}</span>${opt.description?`<span class="interaction-opt-desc">${esc(opt.description)}</span>`:''}</span></label>`).join('');
  const customHtml=q.allowCustom!==false?`<input class="interaction-custom" type="text" maxlength="500" placeholder="可选：补充说明或自定义要求" value="${esc(ans.customText||'')}">`:'';
  const stepperHtml=questions.length>1?`<div class="interaction-stepper">${questions.map((item,i)=>`<button type="button" class="interaction-step-dot${i===step?' is-active':''}${isWizardAnswerFilled(answers[i])?' is-done':''}" data-interaction-step="${i}" title="${esc(item.header||item.question||`问题 ${i+1}`)}">${i+1}</button>`).join('')}<span class="interaction-step-counter">${step+1} / ${questions.length}</span></div>`:'';
  const prevBtn=questions.length>1&&step>0?`<button type="button" data-interaction-prev="${esc(id)}">上一题</button>`:'';
  const primaryBtn=step<questions.length-1?`<button type="button" class="primary" data-interaction-next="${esc(id)}">下一题</button>`:`<button type="button" class="primary" data-interaction-submit="${esc(id)}">确认选择</button>`;
  card.innerHTML=`<div class="interaction-head"><strong>需要你的确认</strong>${stepperHtml}</div><div class="interaction-question-block${highlightIncomplete?' is-incomplete':''}" data-question-id="${esc(qid)}">${headerHtml}<div class="interaction-sub">${esc(q.question??'')}</div><div class="interaction-options">${optionsHtml}</div>${customHtml}${highlightIncomplete?'<div class="interaction-hint">请先选择一项或填写补充说明，或点击「跳过此步」</div>':''}</div><div class="interaction-actions"><button type="button" data-interaction-stop="${esc(id)}">取消任务</button><button type="button" data-interaction-skip="${esc(id)}">跳过此步</button>${prevBtn}${primaryBtn}</div>`;
}
function renderInteractionCard(activeRun){
  const card=$('interaction-card');
  if(!card)return;
  const interaction=activeRun?.status==='waiting_user'?activeRun.pendingInteraction:null;
  if(!interaction){card.hidden=true;card.innerHTML='';renderedInteractionId='';interactionWizard=null;return;}
  card.hidden=false;
  if(renderedInteractionId===interaction.id)return;
  renderedInteractionId=interaction.id;
  if(interaction.kind==='ask_user'){
    const questions=Array.isArray(interaction.questions)&&interaction.questions.length?interaction.questions:[{id:'q_1',question:interaction.question??'',options:interaction.options??[],multiSelect:interaction.multiSelect,allowCustom:interaction.allowCustom}];
    interactionWizard={
      id:interaction.id,
      step:0,
      questions,
      answers:questions.map((q,idx)=>({questionId:String(q.id||`q_${idx+1}`),selectedIds:[],customText:''})),
    };
    renderAskUserStep(card);
    return;
  }
  interactionWizard=null;
  const siteText=interaction.origin||interaction.url||'当前目标网页';
  card.innerHTML=`<strong>${interaction.userInitiated?'你已接管网页操作':'需要你接管网页操作'}</strong><div class="interaction-sub">${esc(interaction.reason??'请先在网页中完成人工操作后继续')}</div><pre>${esc(siteText)}${interaction.expectedState?`\n预期状态 ${esc(interaction.expectedState)}`:''}</pre><div class="interaction-note">接管期间代理暂停网页操作。归还控制权后，代理会重新核对页面。</div><div class="interaction-actions"><button type="button" data-interaction-stop="${esc(interaction.id)}">取消任务</button>${!interaction.userInitiated?`<button type="button" data-interaction-skip="${esc(interaction.id)}">跳过此步</button>`:''}<button type="button" class="primary" data-handoff-resume="${esc(interaction.id)}">归还控制权</button></div>`;
}
const messageNodes=new Map();
const turnView=createTurnView(messageList);
const responseTimer=createResponseTimer({onTick:renderResponseTimings});
window.addEventListener('pagehide',()=>responseTimer.dispose());
function renderResponseTimings(){
  const timing=responseTimer.current(),live=timing?.chatId===chatId?timing:null;
  turnView.tick(live);

}
function visibleMessages(chat){
  const items=chat?.messages.items??[];
  if(!chat||streamRun?.chatId!==chat.id)return items;
  const merged=items.map(message=>{
    const live=streamRun.messages.get(message._position);
    if(!live||message.role!=='assistant'||message.tool_calls)return message;
    const merged={...message,...(live.runId?{runId:live.runId}:{}),...(Number.isFinite(live.reasoningElapsedMs)?{reasoningElapsedMs:live.reasoningElapsedMs}:{})};
    for(const field of ['content','reasoning'])if(typeof live[field]==='string'&&live[field].length>(message[field]?.length??0))merged[field]=live[field];
    if((!message.reasoningStatus||message.reasoningStatus==='thinking')&&live.reasoningStatus)merged.reasoningStatus=live.reasoningStatus;
    return merged;
  });
  const position=(merged.at(-1)?._position??-1)+1;
  const live=streamRun.messages.get(position);
  if(live&&(live.content||live.reasoning))merged.push({_position:position,role:'assistant',...live});
  return merged;
}
function renderMessages(){
  const chat=currentChat?.id===chatId?currentChat:null,run=runningChat();
  renderTodoPanel(run);
  const messages=visibleMessages(chat),traces=chat?.traces.items??[];
  const traceById=new Map(mergeLinkedTraces(chat?.linkedTraces,traces).map(trace=>[trace.id,trace]));
  const toolResults=new Map(messages.filter(message=>message.role==='tool').map(message=>[message.tool_call_id,message.content]));
  responseTimer.observe(run,chatId);
  if(renderedChatId!==chatId){
    renderedChatId=chatId;
    turnView.reset();
    messageList.replaceChildren();
    messageNodes.clear();
  }
  welcome.hidden=!!(messages.length||run);
  moreMessages.hidden=chat?.messages.nextCursor==null;
  const visiblePositions=new Set();
  for(const message of messages){
    if(message.role!=='user'&&(message.role!=='assistant'||(!message.content&&!message.reasoning&&!message.tool_calls?.length)))continue;
    const position=message._position;
    let entry=messageNodes.get(position);
    if(!entry){
      const node=document.createElement('div');
      entry={node};
      messageNodes.set(position,entry);
    }
    const {node}=entry;
    entry.message=message;
    if(message.role==='assistant'&&!entry.process){
      entry.body=document.createElement('div');entry.body.className='message-body';
      entry.process=createMessageProcess(node,entry.body);
    }
    const attachmentKey=JSON.stringify(message.attachments??[]);
    if(entry.role!==message.role||entry.content!==message.content||entry.attachmentKey!==attachmentKey){
      entry.attachmentKey=attachmentKey;
      entry.role=message.role;
      entry.content=message.content;
      node.className=`message ${message.role}`;
      if(message.role==='user'){
        node.textContent=message.content;
        if(message.attachments?.length)chatImages.renderMessage(node,message.attachments,chatId);
      }
      else entry.body.innerHTML=markdown(message.content??'');
    }
    if(message.role==='assistant'){
      const thinking=run?.runId===message.runId&&!!run&&message.reasoningStatus==='thinking'&&!message.content&&!message.tool_calls?.length;
      entry.process.render(message,traceById,{thinking,pending:!!run&&position>=run.messageStartIndex,results:toolResults});
    }
    node.dataset.position=position;
    visiblePositions.add(position);
  }
  for(const [position,entry] of messageNodes)if(!visiblePositions.has(position)){entry.node.remove();messageNodes.delete(position);}
  const runTraces=run?[...traceById.values()].filter(trace=>trace.runId===run.runId&&trace.source!=='system_preload'):[];
  turnView.render(messages,messageNodes,chat?.turnRuns??[],run,recentToolActivity(runTraces));

  let phase='',streamingAnswer=false;
  if(run){
    const streamPhase=currentModelPhase(run,chat?.messages.items.at(-1),streamRun,chat?.streaming);
    const runningTraces=runTraces.filter(trace=>traceStatus(trace)==='running');
    const taskRunning=run.workers?.some(worker=>worker.status==='running'||worker.status==='queued');
    if(composer.phase()==='stopping')phase='正在停止';
    else if(state.permission?.runId===run.runId||run.status==='waiting_permission')phase='等待授权';
    else if(run.status==='waiting_user')phase='等待确认';
    else if(taskRunning)phase='子任务执行中';
    else if(runningTraces.length===1)phase=toolOperation(runningTraces[0].name).current;
    else if(runningTraces.length>1)phase=`正在执行 ${runningTraces.length} 次工具调用`;
    else if(streamPhase==='thinking')phase='模型思考中';
    else if(streamPhase==='tool_calls')phase='正在准备工具调用';
    else if(streamPhase==='generating'){
      phase='正在生成';
      streamingAnswer=true;
    }
  }
  turnView.phase(phase,{streamingAnswer});
  renderResponseTimings();
}
function renderConfigs(){
  renderConfigCards('model-list','data-model-card',state.settings.models,m=>`<article class="config-card" data-model-card="${esc(m.id)}"><div class="config-top"><h3>${esc(m.name)}</h3><span class="badge">OpenAI 兼容</span></div><p>${esc(m.model)}</p><div class="meta">${esc(m.baseURL)}<br>上下文 · ${esc(formatTokens(m.contextWindow||DEFAULT_CONTEXT_WINDOW))}${m.reasoningEffort?` · 推理 · ${esc(m.reasoningEffort)}`:''} · API Key · ${m.hasKey?'••••••••':'未设置'}</div><div class="config-actions"><button data-model-edit="${esc(m.id)}">编辑</button><button data-model-test="${esc(m.id)}">测试连接</button><button data-model-remove="${esc(m.id)}">移除</button></div></article>`,'还没有模型连接<br>添加 Base URL、API Key 和模型 ID，即可开始。');
  $('builtin-skills').innerHTML=(state.builtinSkills??[]).map(skill=>{
    const server=state.settings.mcp.find(item=>item.id===skill.serviceId);
    const status=builtinSkillStatus(skill,state.settings.mcp)||state.mcp.find(item=>item.id===skill.serviceId)?.status||'未连接';
    return `<article class="config-card"><div class="config-top"><h3>${esc(skill.name)}</h3><span class="badge">内置</span></div><p>${esc(skill.description??'')}</p><div class="meta">${esc(status)}</div><div class="config-actions"><button type="button" data-skill-directory="${esc(skill.id)}" data-skill-source="builtin" title="打开技能目录">查看</button>${server?`<button type="button" data-skill-service="${esc(server.id)}" ${state.running?'disabled':''}>配置 ${esc(server.name)}</button>`:''}</div></article>`;
  }).join('');
  $('imported-skills').innerHTML=state.settings.skills.map(s=>{
    const issue=Object.hasOwn(state.skillMigrationIssues??{},s.id)?state.skillMigrationIssues[s.id]:'';
    return `<article class="config-card"><div class="config-top"><h3>${esc(s.name)}</h3><span class="badge">${s.enabled?'已启用':'已停用'}</span></div><p>${esc(s.description)}</p>${issue?`<div class="meta">${esc(issue)}</div>`:''}<div class="config-actions"><button type="button" data-skill-directory="${esc(s.id)}" title="打开技能目录">查看</button><button data-skill-toggle="${esc(s.id)}" data-enabled="${!s.enabled}">${s.enabled?'停用':'启用'}</button><button data-skill-remove="${esc(s.id)}">移除</button></div></article>`;
  }).join('');
  renderConfigCards('mcp-list','data-mcp-card',state.settings.mcp,m=>{
    const status=state.mcp.find(x=>x.id===m.id),builtin=m.type==='builtin',busy=!!state.running;
    const tools=status?.tools??[];
    const classifications=[['unknown','未确认'],['readonly','只读'],['side_effect','有副作用']];
    const classificationControls=builtin?'':`<p class="field-hint">只读分类由你确认；服务声明仅供参考。工具定义变化后需重新确认。</p><div class="config-actions">${classifications.map(([value,label])=>`<button data-mcp-classify="${esc(m.id)}" data-classification="${value}" data-all="true" data-tool-snapshot="${esc(JSON.stringify(tools.map(t=>({name:t.name,fingerprint:t.fingerprint}))))}" ${busy?'disabled':''}>全部设为${label}</button>`).join('')}</div>${tools.map(t=>`<div class="meta"><strong>${esc(t.name)}</strong> · ${esc(classifications.find(([v])=>v===t.classification)?.[1]||'未确认')}${t.readOnlyHint===true?' · 服务声明只读':''}<p>${esc(t.description||'')}</p><div class="config-actions">${classifications.map(([value,label])=>`<button data-mcp-classify="${esc(m.id)}" data-tool-name="${esc(t.name)}" data-fingerprint="${esc(t.fingerprint)}" data-classification="${value}" aria-pressed="${t.classification===value}" ${busy?'disabled':''}>${label}</button>`).join('')}</div></div>`).join('')}`;
    const id=esc(m.id), disabled=busy?'disabled':'';
    const credential=m.package?.credentialLabel;
    const source=m.package?'内置 MCP':builtin?'内置 · Filesystem':m.type==='stdio'?'本地 stdio':'Streamable HTTP';
    const endpoint=m.package?'':builtin?m.directory:m.command||m.url;
    const description=m.package?.description??(builtin?'AI 仅可在此工作目录内读取和写入文件，无需 API Key。':'');
    let configure='';
    if(m.package){
      if(credential)configure=`<button data-builtin-credential-edit="${id}" ${disabled}>配置令牌</button>`;
    }else if(builtin){
      configure=`<button data-filesystem-choose ${disabled}>选择目录</button><button data-filesystem-open>打开目录</button>`;
    }else{
      configure=`<button data-mcp-edit="${id}" ${disabled}>编辑</button>`;
    }
    return `<article class="config-card mcp-card" data-mcp-card="${id}">
      <div class="config-top">
        <h3>${esc(m.name)}</h3>
        <span class="badge">${source}</span>
        <div class="mcp-summary">
          <span>${m.enabled?esc(status?.status||'未连接'):'已停用'} · ${tools.length} 个工具</span>
          ${credential?`<span>${esc(credential)} · ${m.hasSecrets?'已保存':'未设置'}</span>`:!builtin?`<span>敏感配置 · ${m.hasSecrets?'••••••••':'未设置'}</span>`:''}
        </div>
      </div>
      ${endpoint?`<div class="meta">${esc(endpoint)}</div>`:''}
      ${description?`<p class="mcp-description">${esc(description)}</p>`:''}
      <div class="mcp-card-footer">
        ${tools.length?`<details><summary>查看工具</summary>${classificationControls||`<p>${tools.map(t=>esc(t.name)).join(' / ')}</p>`}</details>`:''}
        <div class="config-actions">
          ${configure}
          <button data-mcp-test="${id}" ${disabled}>测试连接</button>
          <button data-mcp-toggle="${id}" data-enabled="${!m.enabled}" ${busy||(credential&&!m.hasSecrets)?'disabled':''}>${m.enabled?'停用':'启用'}</button>
          ${builtin||m.package?'':`<button data-mcp-remove="${id}" ${disabled}>移除</button>`}
        </div>
      </div>
    </article>`;
  },'连接你的工具与服务<br>支持本地 stdio 和远程 Streamable HTTP。');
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
      mcpTools.push({name:t.name,limitKey:t.limitKey,description:t.description||t.name,sourceType:'mcp',sourceLabel:`MCP · ${cfg.name}`});
    }
  }
  const allTools=[...(state.builtinTools??[]),...mcpTools];
  toolsView.render(allTools,pendingMcp);
}
function openSettings(part='models'){section=part;act('settings',{open:true});}
const settingsConfirm=$('settings-confirm');
let settingsConfirmationPending=false;
async function confirmSettingsChange(title,detail,label,action){
  if(settingsConfirmationPending)return;
  settingsConfirmationPending=true;
  try{
    $('settings-confirm-title').textContent=title;
    $('settings-confirm-detail').textContent=detail;
    $('settings-confirm-action').textContent=label;
    settingsConfirm.returnValue='cancel';
    settingsConfirm.showModal();
    await new Promise(resolve=>settingsConfirm.addEventListener('close',resolve,{once:true}));
    if(settingsConfirm.returnValue==='confirm')await action();
  }catch{
    // call() already reports the failure.
  }finally{
    settingsConfirmationPending=false;
  }
}
const settingsRemovals=[
  {flag:'modelRemove',list:'models',method:'model.remove',title:'移除模型？',
    effect:'将移除此模型的连接配置和应用内保存的 API Key。对话历史会保留。'},
  {flag:'skillRemove',list:'skills',method:'skill.remove',title:'移除技能？',
    effect:'将移除此技能配置，并删除应用内已导入的技能文件（原导入源目录不受影响）。'},
  {flag:'mcpRemove',list:'mcp',method:'mcp.remove',title:'移除 MCP 服务？',
    effect:'将移除此服务的连接配置和保存的凭据。'}
];
const inlineEditors={
  'model-form':{section:'section-models',list:'model-list',attr:'data-model-card'},
  'mcp-form':{section:'section-mcp',list:'mcp-list',attr:'data-mcp-card'},
  'builtin-credential-form':{section:'section-mcp',list:'mcp-list',attr:'data-mcp-card'}
};
const configCardMarkup=new WeakMap();
const credentialEditors={};
for(const [formId,inputId,read] of [
  ['model-form','model-key',id=>call('model.key.get',{id})],
  ['mcp-form','mcp-secrets',async id=>{const secrets=await call('mcp.secrets.get',{id});return Object.keys(secrets).length?JSON.stringify(secrets,null,2):'';}],
  ['builtin-credential-form','builtin-token',async id=>{
    const server=state.settings.mcp.find(item=>item.id===id),key=server?.package?.credentialKey;
    const secrets=await call('mcp.secrets.get',{id});return secrets[key]??'';
  }],
]){
  const form=$(formId),status=document.createElement('p');
  status.className='field-hint';status.setAttribute('role','status');
  form.insertBefore(status,form.querySelector(':scope > :is(.form-actions,.mcp-form-footer)'));
  credentialEditors[formId]=createCredentialEditor({input:$(inputId),submit:form.querySelector('[type="submit"]'),status,read});
}
function closeCredentialEditor(id){
  const form=$(id);
  form.hidden=true;form.reset();credentialEditors[id].reset();placeEditor(id);
  if(id==='mcp-form'){mcpTypePicker.close();mcpTypePicker.setValue('stdio');mcpType();}
}
function closeCredentialEditors(){
  for(const id of Object.keys(credentialEditors))if(!$(id).hidden)closeCredentialEditor(id);
}

function renderConfigCards(listId,attr,items,renderCard,emptyMessage){
  const list=$(listId);
  const slots=new Map([...list.children].map(slot=>[slot.firstElementChild?.getAttribute(attr),slot]));
  const cards=items.length?items.map(item=>[item.id,renderCard(item)]):[[null,`<div class="empty-list">${emptyMessage}</div>`]];
  let position=list.firstElementChild;
  for(const [id,markup] of cards){
    const existing=slots.get(id),slot=existing??document.createElement('div');
    slots.delete(id);
    if(configCardMarkup.get(slot)!==markup){
      const template=document.createElement('template');
      template.innerHTML=markup;
      const card=template.content.firstElementChild,previous=slot.firstElementChild;
      if(previous){
        const details=card.querySelector('details');
        if(details)details.open=previous.querySelector('details')?.open??false;
        previous.replaceWith(card);
      }else slot.append(card);
      configCardMarkup.set(slot,markup);
    }
    if(!existing)list.insertBefore(slot,position);
    // moveBefore keeps a focused editor mounted when a saved configuration changes order.
    else if(slot!==position)list.moveBefore(slot,position);
    position=slot.nextElementSibling;
  }
  for(const slot of slots.values()){
    for(const form of slot.querySelectorAll('form.editor'))placeEditor(form.id);
    slot.remove();
  }
}
function placeEditor(formId,id=''){
  const cfg=inlineEditors[formId],form=$(formId),list=$(cfg.list),section=$(cfg.section);
  const slot=id?[...list.children].find(el=>el.firstElementChild?.getAttribute(cfg.attr)===id):null;
  const parent=slot??section;
  if(form.parentElement!==parent)parent.appendChild(form);
}
const modelReasoningPicker=bindDropdown($('model-reasoning-trigger'),$('model-reasoning-menu'),option=>{$('model-reasoning').value=option.dataset.value;});
function editModel(id){closeCredentialEditors();const m=state.settings.models.find(m=>m.id===id);$('model-form').hidden=false;$('model-id').value=m?.id??'';$('model-name').value=m?.name??'';$('model-base').value=m?.baseURL??'';$('model-name-id').value=m?.model??'';$('model-context').value=m?.contextWindow??DEFAULT_CONTEXT_WINDOW;$('model-reasoning').value=m?.reasoningEffort??'';modelReasoningPicker.close();modelReasoningPicker.setValue($('model-reasoning').value);$('model-key').placeholder='输入 API Key（可选）';$('model-form-title').textContent=m?'编辑模型':'添加模型';placeEditor('model-form',m?.id);void credentialEditors['model-form'].load(m?.id);$('model-name').focus({preventScroll:true});$('model-form').scrollIntoView({block:'start'});}
const mcpTypePicker=bindDropdown($('mcp-type-trigger'),$('mcp-type-menu'),option=>{$('mcp-type').value=option.dataset.value;mcpType();});
function mcpType(){const http=$('mcp-type').value==='http';$('mcp-http').hidden=!http;$('mcp-stdio').hidden=http;}
function editMCP(id){closeCredentialEditors();const m=state.settings.mcp.find(m=>m.id===id);$('mcp-form').hidden=false;$('mcp-id').value=m?.id??'';$('mcp-name').value=m?.name??'';$('mcp-type').value=m?.type??'stdio';mcpTypePicker.close();mcpTypePicker.setValue($('mcp-type').value);$('mcp-command').value=m?.command??'';$('mcp-args').value=JSON.stringify(m?.args??[],null,2);$('mcp-url').value=m?.url??'';$('mcp-enabled').checked=m?.enabled??false;mcpType();placeEditor('mcp-form',m?.id);void credentialEditors['mcp-form'].load(m?.id);$('mcp-name').focus({preventScroll:true});$('mcp-form').scrollIntoView({block:'start'});}
function editBuiltinCredential(id){
  const server=state.settings.mcp.find(service=>service.id===id);
  if(!server?.package?.credentialLabel)return;
  closeCredentialEditors();
  const form=$('builtin-credential-form');
  form.dataset.serverId=server.id;
  $('builtin-credential-title').textContent='配置 '+server.name;
  $('builtin-credential-label').textContent=server.package.credentialLabel;
  $('builtin-credential-hint').textContent=server.package.credentialHint??'';
  $('builtin-credential-clear').disabled=!server.hasSecrets;
  form.hidden=false;
  placeEditor('builtin-credential-form',server.id);
  form.scrollIntoView({behavior:'smooth',block:'nearest'});
  void credentialEditors['builtin-credential-form'].load(server.id);
}
async function saveBuiltinCredential(server,token){
  const form=$('builtin-credential-form');
  const buttons=[...form.querySelectorAll('button:not(:disabled)')];
  buttons.forEach(button=>{button.disabled=true;});
  try{
    await call('mcp.save',{value:{id:server.id,type:'builtin',provider:server.provider,token}});
    closeCredentialEditor('builtin-credential-form');
    toast(token?`${server.name} 令牌已保存`:`${server.name} 令牌已清除，服务已停用`);
    await refresh();
  }catch{}finally{buttons.forEach(button=>{button.disabled=false;});}
}
$('new-tab').onclick=()=>act('tab.new');$('tabs').onclick=e=>{const close=e.target.closest('[data-close-tab]');if(close)act('tab.close',{id:close.dataset.closeTab});else{const t=e.target.closest('[data-tab]');if(t)act('tab.select',{id:t.dataset.tab});}};
$('tabs').oncontextmenu=e=>{const t=e.target.closest('[data-tab]');if(!t)return;e.preventDefault();void act('tab.menu',{id:t.dataset.tab});};
$('tabs').onkeydown=e=>{if(e.key==='Enter'||e.key===' ')e.target.closest('[data-tab]')?.click();};
document.querySelectorAll('[data-window]').forEach(b=>b.onclick=()=>act('window',{action:b.dataset.window}));
$('navigate').onsubmit=e=>{e.preventDefault();$('url').blur();void act('omnibox.open',{open:false});act('navigate',{url:$('url').value});};
let omniboxTimer;
function updateOmnibox(){
  if(isAiFloat)return;
  const rect=$('navigate').getBoundingClientRect();
  void act('omnibox.open',{open:true,x:Math.round(rect.left),y:Math.round(rect.bottom+4),width:Math.round(rect.width),query:$('url').value});
}
$('url').onfocus=()=>updateOmnibox();
$('url').oninput=()=>{clearTimeout(omniboxTimer);omniboxTimer=setTimeout(updateOmnibox,120);};
$('url').onblur=()=>{clearTimeout(omniboxTimer);setTimeout(()=>void act('omnibox.open',{open:false}),150);};
$('url').onkeydown=e=>{
  if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();void act('omnibox.nav',{key:e.key});}
  else if(e.key==='Escape'){void act('omnibox.open',{open:false});$('url').blur();}
};
async function openBookmarkPopover(){
  const active=state?.tabs?.find(t=>t.id===state.active);
  if(!active?.url)return;
  const rect=$('bookmark-toggle').getBoundingClientRect();
  void act('bookmark.popover',{open:true,anchorRight:Math.round(rect.right)});
}
$('bookmark-toggle').onclick=()=>void openBookmarkPopover();
let activeBookmarkFolder='';
let bookmarkFoldersCache=[];
let bookmarkSearchTimer,browserHistorySearchTimer;
const recordMenu=createRecordMenu($('record-menu'));
const nameEditor=createNameEditor($('name-editor-template').content.firstElementChild.cloneNode(true));
const browserListMarkup=new WeakMap();
let editorPage,editorProfileId,bookmarkProfileId,bookmarkRequest=0,browserHistoryRequest=0;
function syncBrowserControls(page){
  recordMenu.sync();
  if(editorPage && (editorPage!==page || editorProfileId!==state.profile?.id || (page==='settings'&&section!=='profiles'))){
    nameEditor.close();
    editorPage=null;
  }
}
function updateBrowserList(id,markup){
  const list=$(id);
  if(browserListMarkup.get(list)===markup)return;
  const editorFocused=list.contains(document.activeElement)&&nameEditor.isFocused();
  list.innerHTML=markup;
  browserListMarkup.set(list,markup);
  nameEditor.sync(editorFocused);
  recordMenu.sync();
}
function recordMenuButton(type,id,label,folderId=''){
  return `<button type="button" class="record-more" data-record-menu="${type}" data-record-id="${esc(id)}" data-folder-id="${esc(folderId)}" aria-label="${esc(label)}" title="更多操作" aria-haspopup="menu" aria-controls="record-menu" aria-expanded="false">${icon('moreVertical')}</button>`;
}
function walkFolderTree(folders,visit){
  const byParent=new Map();
  for(const f of folders){const p=f.parentId||'';if(!byParent.has(p))byParent.set(p,[]);byParent.get(p).push(f);}
  const walk=(parentId,depth)=>{
    for(const f of byParent.get(parentId)||[]){visit(f,depth);walk(f.id,depth+1);}
  };
  walk('',0);
}
const formatHistoryDay=formatDayLabel;
function formatTimeHM(ts){const d=new Date(ts||0);return `${String(d.getHours()).padStart(2,'0')}:${String(d.getMinutes()).padStart(2,'0')}`;}
async function loadBookmarks(){
  const request=++bookmarkRequest;
  const profileId=state.profile?.id;
  if(bookmarkProfileId!==profileId){
    bookmarkProfileId=profileId;
    activeBookmarkFolder=profileId?`${profileId}:bar`:'bar';
  }
  try{
    const bmQuery=$('bookmark-search').value.trim();
    let bRes=await call('bookmark.list',{folderId:bmQuery?'':activeBookmarkFolder,query:bmQuery});
    if(request!==bookmarkRequest||profileId!==state.profile?.id)return;
    bookmarkFoldersCache=bRes.folders??[];
    $('bookmark-folder-add').disabled=!bookmarkFoldersCache.length;
    if(bookmarkFoldersCache.length&&!bookmarkFoldersCache.some(f=>f.id===activeBookmarkFolder)){
      activeBookmarkFolder=bookmarkFoldersCache[0].id;
      if(!bmQuery)bRes=await call('bookmark.list',{folderId:activeBookmarkFolder});
      if(request!==bookmarkRequest||profileId!==state.profile?.id)return;
    }
    const treeRows=[];
    walkFolderTree(bookmarkFoldersCache,(f,depth)=>{
      treeRows.push(`<div class="bookmark-folder-row${!bmQuery&&f.id===activeBookmarkFolder?' active':''}" data-folder-row="${esc(f.id)}" data-depth="${Math.min(depth,6)}"><button type="button" class="bookmark-folder-btn" data-bm-folder="${esc(f.id)}"${!bmQuery&&f.id===activeBookmarkFolder?' aria-current="true"':''}>${icon('folder')}<span>${esc(f.name)}</span></button>${f.parentId?recordMenuButton('folder',f.id,`文件夹“${f.name}”的操作`):''}</div>`);
    });
    updateBrowserList('bookmark-folders',treeRows.join(''));
    const curFolder=bookmarkFoldersCache.find(f=>f.id===activeBookmarkFolder);
    $('bookmark-folder-title').textContent=bmQuery?`搜索：${bmQuery}`:(curFolder?.name??'书签栏');
    updateBrowserList('bookmark-list',(bRes.items??[]).map(b=>`<div class="browser-record"><button type="button" class="browser-record-open" data-record-url="${esc(b.url)}"><span class="browser-record-title">${esc(b.title)}</span><span class="browser-record-url">${esc(b.url)}</span></button>${recordMenuButton('bookmark',b.id,`书签“${b.title}”的操作`,b.folderId)}</div>`).join('')||`<div class="browser-records-empty">${bmQuery?'没有匹配的书签':'此文件夹暂无书签'}</div>`);
  }catch{}
}
let historySubTab='visits';
function renderProfiles(){
  const list=$('profile-list');if(!list)return;
  const items=state?.profiles??[];
  const activeId=state?.incognito?'':(state?.profile?.id??'');
  updateBrowserList('profile-list',items.map(p=>{
    const isCurrent=p.id===activeId;
    return `<article class="config-card profile-row" data-profile-row="${esc(p.id)}"><div class="config-top"><div class="profile-card-title"><span class="profile-dot" data-avatar-color="${esc(p.avatarColor||'#2f6f4e')}"></span><h3>${esc(p.name)}</h3>${isCurrent?'<span class="badge">当前使用</span>':''}</div><div class="profile-actions">${isCurrent?'':`<button type="button" class="text-button" data-profile-select="${esc(p.id)}">切换</button>`}${recordMenuButton('profile',p.id,`身份“${p.name}”的操作`)}</div></div></article>`;
  }).join('')||'<div class="browser-records-empty">暂无本地身份</div>');
  for(const dot of list.querySelectorAll('[data-avatar-color]'))dot.style.backgroundColor=dot.dataset.avatarColor;
}
async function loadBrowserHistory(){
  const request=++browserHistoryRequest;
  const profileId=state.profile?.id;
  try{
    const q=$('browser-history-search').value;
    if(historySubTab==='searches'){
      const sRes=await call('searchHistory.list',{query:q});
      if(request!==browserHistoryRequest||profileId!==state.profile?.id)return;
      let lastDay='';
      updateBrowserList('browser-history-list',(sRes.items??[]).map(s=>{
        const day=formatHistoryDay(s.searchedAt),head=day!==lastDay?`<h3 class="history-day-group">${esc(day)}</h3>`:'';lastDay=day;
        return `${head}<div class="browser-record"><span class="browser-record-time">${esc(formatTimeHM(s.searchedAt))}</span><button type="button" class="browser-record-open" data-record-url="${esc(s.query)}"><span class="browser-record-title">${esc(s.query)}</span><span class="browser-record-url">搜索词 · ${esc(s.engineId||'bing')} · ${s.count||1} 次</span></button>${recordMenuButton('search',s.id,`搜索记录“${s.query}”的操作`)}</div>`;
      }).join('')||'<div class="browser-records-empty">暂无地址栏搜索记录</div>');
      return;
    }
    const hRes=await call('history.list',{query:q});
    if(request!==browserHistoryRequest||profileId!==state.profile?.id)return;
    let lastDay='';
    updateBrowserList('browser-history-list',(hRes.items??[]).map(h=>{
      const day=formatHistoryDay(h.visitedAt),head=day!==lastDay?`<h3 class="history-day-group">${esc(day)}</h3>`:'';lastDay=day;
      return `${head}<div class="browser-record"><span class="browser-record-time">${esc(formatTimeHM(h.visitedAt))}</span><button type="button" class="browser-record-open" data-record-url="${esc(h.url)}"><span class="browser-record-title">${esc(h.title)}</span><span class="browser-record-url">${esc(h.url)}</span></button>${recordMenuButton('history',h.id,`历史记录“${h.title}”的操作`)}</div>`;
    }).join('')||'<div class="browser-records-empty">暂无浏览历史</div>');
  }catch{}
}
$('bookmark-search').oninput=()=>{clearTimeout(bookmarkSearchTimer);bookmarkSearchTimer=setTimeout(()=>void loadBookmarks(),200);};
$('browser-history-search').oninput=()=>{clearTimeout(browserHistorySearchTimer);browserHistorySearchTimer=setTimeout(()=>void loadBrowserHistory(),200);};
document.querySelectorAll('[data-history-tab]').forEach(btn=>btn.onclick=()=>{
  historySubTab=btn.dataset.historyTab;
  document.querySelectorAll('[data-history-tab]').forEach(b=>{
    const selected=b.dataset.historyTab===historySubTab;
    b.classList.toggle('active',selected);
    b.setAttribute('aria-pressed',String(selected));
  });
  void loadBrowserHistory();
});
$('browser-history-clear').onclick=()=>void confirmSettingsChange('清空全部历史？','这将永久删除当前身份下的浏览历史与地址栏搜索词记录，无法恢复。','清空',async()=>{
  await call('browser.clearData',{range:'all',history:true,searchHistory:true});
  await loadBrowserHistory();toast('已清空全部历史');
});
function editBrowserName(type,id=''){
  const folder=type==='folder',creating=!id;
  const item=(folder?bookmarkFoldersCache:state.profiles??[]).find(entry=>entry.id===id);
  if(!creating&&!item)return;
  const createId=folder?'bookmark-folder-create':'profile-create';
  const addId=folder?'bookmark-folder-add':'profile-add-btn';
  const locate=()=>creating?$(createId):document.querySelector(`[data-${type}-row="${CSS.escape(id)}"]`);
  const parentId=activeBookmarkFolder;
  editorPage=folder?'bookmarks':'settings';
  editorProfileId=state.profile?.id;
  nameEditor.open({
    locate,creating,label:folder?'文件夹名称':'身份名称',maxLength:folder?120:60,name:item?.name??'',
    focusTarget:()=>locate()?.querySelector('.record-more')??$(addId),
    save:async name=>{
      if(folder){
        if(creating){
          const created=await api.invoke('bookmark.folder.create',{name,parentId});
          activeBookmarkFolder=created.id;
          $('bookmark-search').value='';
        }else await api.invoke('bookmark.folder.rename',{id,name});
        await loadBookmarks();
      }else{
        await api.invoke(creating?'profile.create':'profile.update',creating?{name}:{id,name});
        if(creating)await resetHistory().catch(()=>{});
        await refresh();
        if(creating)toast('已创建并切换到新身份');
      }
    }
  });
}
$('bookmark-folder-add').onclick=()=>editBrowserName('folder');

function removeRecord(trigger,method,update,fallback,params={}){
  const {recordMenu:type,recordId:id}=trigger.dataset;
  const selector=`[data-record-menu="${type}"]`;
  const buttons=[...document.querySelectorAll(selector)];
  const index=buttons.indexOf(trigger);
  const nextId=(buttons[index+1]??buttons[index-1])?.dataset.recordId;
  void (async()=>{
    try{
      await call(method,{id,...params});
      const restoreFocus=document.activeElement===trigger;
      await update();
      if(restoreFocus&&document.activeElement===document.body){
        const next=nextId&&document.querySelector(`${selector}[data-record-id="${CSS.escape(nextId)}"]`);
        (next||$(fallback)).focus({preventScroll:true});
      }
    }catch{}
  })();
}

async function removeBookmarkFolder(folder){
  const id=folder.id,profileId=state.profile?.id;
  async function update(){
    await loadBookmarks();
    if(document.activeElement===document.body)$('bookmark-folder-add').focus();
  }
  try{
    if(await call('bookmark.folder.remove',{id,onlyIfEmpty:true})){
      await update();
      return;
    }
    if(state.profile?.id!==profileId||$('bookmarks-page').hidden)return;
    await confirmSettingsChange(`删除文件夹“${folder.name}”？`,'将同时删除该文件夹及其子文件夹内的所有书签，无法恢复。','删除',async()=>{
      await call('bookmark.folder.remove',{id});
      await update();
    });
  }catch{}
}

function toggleRecordMenu(trigger,edge){
  const {recordMenu:type,recordId:id,folderId}=trigger.dataset;
  let items;
  if(type==='folder'){
    const folder=bookmarkFoldersCache.find(entry=>entry.id===id);
    if(!folder)return;
    items=[
      {text:'重命名',action:()=>editBrowserName('folder',id)},
      {text:'删除文件夹',action:()=>void removeBookmarkFolder(folder)}
    ];
  }else if(type==='profile'){
    const profile=state.profiles.find(entry=>entry.id===id);
    if(!profile)return;
    items=[
      {text:'重命名',action:()=>editBrowserName('profile',id)},
      {text:'删除身份',action:()=>void confirmSettingsChange(`删除身份“${profile.name}”？`,'将永久删除该身份的历史记录、书签、网站登录状态和 AI 对话，无法恢复。','删除身份',async()=>{
        await call('profile.delete',{id});
        await resetHistory().catch(()=>{});await refresh();toast('身份及关联数据已删除');
      })}
    ];
  }else if(type==='bookmark'){
    items=[
      {text:'移动到文件夹…',keepOpen:true,action:()=>{
        const folders=[];
        walkFolderTree(bookmarkFoldersCache,(folder,depth)=>folders.push({
          text:`${'　'.repeat(Math.min(depth,6))}${folder.name}`,current:folder.id===folderId,
          action:()=>{if(folder.id!==folderId)removeRecord(trigger,'bookmark.move',loadBookmarks,'bookmark-search',{folderId:folder.id});}
        }));
        recordMenu.open(trigger,folders,{label:'移动到文件夹'});
      }},
      {text:'删除书签',action:()=>removeRecord(trigger,'bookmark.remove',loadBookmarks,'bookmark-search')}
    ];
  }else{
    const method=type==='search'?'searchHistory.remove':'history.remove';
    items=[{text:'删除记录',action:()=>removeRecord(trigger,method,loadBrowserHistory,'browser-history-search')}];
  }
  recordMenu.toggle(trigger,items,{edge});
}
$('workspace').addEventListener('keydown',event=>{
  const trigger=event.target.closest('[data-record-menu]');
  if(!trigger||!['ArrowDown','ArrowUp'].includes(event.key))return;
  event.preventDefault();
  toggleRecordMenu(trigger,event.key==='ArrowUp'?'last':'first');
});
$('workspace').addEventListener('click',async e=>{
  const more=e.target.closest('[data-record-menu]');
  if(more){toggleRecordMenu(more);return;}
  const folderBtn=e.target.closest('[data-bm-folder]');
  if(folderBtn){activeBookmarkFolder=folderBtn.dataset.bmFolder;$('bookmark-search').value='';await loadBookmarks();return;}
  const openBtn=e.target.closest('[data-record-url]');
  if(openBtn){await act('navigate',{url:openBtn.dataset.recordUrl});return;}
  const selProf=e.target.closest('[data-profile-select]');
  if(selProf){
    try{
      await call('profile.select',{id:selProf.dataset.profileSelect});
      await resetHistory().catch(()=>{});await refresh();toast('已切换身份');
    }catch{}
  }
});
$('profile-toggle').onclick=()=>{if(!state?.incognito)void act('navigate',{url:'dv://settings/profiles'});};
const onboardingDialog=$('profile-onboarding');
onboardingDialog.addEventListener('cancel',event=>event.preventDefault());
onboardingDialog.addEventListener('keydown',event=>{if(event.key==='Escape')event.preventDefault();});
$('onboarding-profile-name').onkeydown=event=>{
  if(event.key==='Enter'&&!event.isComposing&&!event.repeat)$('onboarding-local').click();
};
$('onboarding-local').onclick=async()=>{
  const button=$('onboarding-local'),errorMessage=$('onboarding-error');
  button.disabled=true;
  errorMessage.hidden=true;
  try{
    await api.invoke('profile.create',{name:$('onboarding-profile-name').value.trim()});
    await resetHistory().catch(()=>{});await refresh();
  }catch(error){
    errorMessage.textContent=error.message.replace(/^Error invoking remote method '[^']+': Error: /,'');
    errorMessage.hidden=false;
    $('onboarding-profile-name').focus();
  }finally{button.disabled=false;}
};
$('onboarding-exit').onclick=()=>void act('window',{action:'close'});
$('profile-add-btn').onclick=()=>editBrowserName('profile');
$('profile-incognito-btn').onclick=()=>void act('window.newIncognito',{});
const searchEngineTrigger=$('search-engine-trigger'),searchEngineCustom=$('search-engine-custom');
const searchEngineNames={bing:'Bing',google:'Google',baidu:'百度',duckduckgo:'DuckDuckGo',custom:'自定义'};
let searchEngineDraft=null;
const searchEnginePicker=bindDropdown(searchEngineTrigger,$('search-engine-menu'),option=>{
  searchEngineDraft={engine:option.dataset.value,customUrl:searchEngineCustom.value};
  searchEngineCustom.hidden=searchEngineDraft.engine!=='custom';
});
function renderSearchEngine(prefs){
  if(!prefs)return;
  const {engine,customUrl}=searchEngineDraft??prefs;
  $('search-engine-badge').textContent=searchEngineNames[prefs.engine]??'Bing';
  searchEnginePicker.setValue(engine);
  searchEngineCustom.hidden=engine!=='custom';
  if(searchEngineCustom.value!==customUrl)searchEngineCustom.value=customUrl;
}
searchEngineCustom.oninput=()=>{
  searchEngineDraft={engine:'custom',customUrl:searchEngineCustom.value};
};
$('search-engine-save').onclick=async event=>{
  const button=event.currentTarget;
  const preferences=searchEngineDraft??state?.browserPrefs;
  if(!preferences||button.disabled)return;
  searchEnginePicker.close();
  button.disabled=searchEngineTrigger.disabled=searchEngineCustom.disabled=true;
  try{
    const saved=await call('browser.prefs.setSearchEngine',preferences);
    await refresh();
    searchEngineDraft=null;
    renderSearchEngine(saved);
    toast('搜索引擎已更新');
  }catch{
    // call() reports the error. Keep the draft available for retry.
  }finally{
    button.disabled=searchEngineTrigger.disabled=searchEngineCustom.disabled=false;
  }
};
function renderAutofillAndDownloadPrefs(prefs){
  if(!prefs)return;
  if($('pref-save-password'))$('pref-save-password').checked=prefs.passwordSavePrompt!==false;
  if($('pref-autofill-password'))$('pref-autofill-password').checked=prefs.passwordAutoFill!==false;
  if($('pref-download-ask'))$('pref-download-ask').checked=!!prefs.downloadAskSave;
  const effectiveDir=prefs.downloadDir||prefs.defaultDownloadDir||'—';
  const downloadDirValue=$('download-dir-value');
  if(downloadDirValue&&downloadDirValue.textContent!==effectiveDir)downloadDirValue.textContent=effectiveDir;
}
async function refreshAutofillCount(){
  try{
    const res=await call('login.list',{query:''});
    const count=(res?.items??[]).length;
    if($('autofill-password-count'))$('autofill-password-count').textContent=`${count} 条`;
  }catch{}
}
for(const openBtn of [$('autofill-open-passwords'),$('autofill-passwords-link')]){
  if(openBtn)openBtn.onclick=()=>void act('tab.new',{url:'dv://passwords'});
}
if($('pref-save-password'))$('pref-save-password').onchange=async e=>{
  try{await act('browser.prefs.setAutofill',{savePrompt:e.target.checked});toast(e.target.checked?'已开启密码保存提示':'已关闭密码保存提示');}catch{renderAutofillAndDownloadPrefs(state?.browserPrefs);}
};
if($('pref-autofill-password'))$('pref-autofill-password').onchange=async e=>{
  try{await act('browser.prefs.setAutofill',{autoFill:e.target.checked});toast(e.target.checked?'已开启自动填充':'已关闭自动填充');}catch{renderAutofillAndDownloadPrefs(state?.browserPrefs);}
};
if($('downloads-open-popover'))$('downloads-open-popover').onclick=()=>{const rect=$('downloads-toggle').getBoundingClientRect();void act('downloads.toggle',{open:true,anchorRight:Math.round(rect.right)});};
if($('download-dir-choose'))$('download-dir-choose').onclick=async()=>{
  try{const res=await call('browser.downloads.chooseDir',{});if(res)toast('默认下载目录已更新');}catch{}
};
if($('pref-download-ask'))$('pref-download-ask').onchange=async e=>{
  try{await act('browser.prefs.setDownloads',{askSave:e.target.checked});toast(e.target.checked?'下载前将询问保存位置':'已恢复直接保存到默认目录');}catch{renderAutofillAndDownloadPrefs(state?.browserPrefs);}
};
let passwordsSearchTimer;
const revealedPasswords=new Map();
async function loadPasswords(){
  try{
    const res=await call('login.list',{query:$('passwords-search')?.value??''});
    const items=res?.items??[],neverList=res?.neverList??[];
    $('passwords-list').innerHTML=items.map(item=>{
      const shown=revealedPasswords.get(item.id);
      return `<div class="browser-record"><div class="browser-record-open"><span class="browser-record-title">${esc(item.origin)}</span><span class="browser-record-url">${esc(item.username||'（无用户名）')} · ${shown!==undefined?`<code>${esc(shown)}</code>`:'••••••••'}</span></div><div class="pw-record-actions"><button type="button" data-pw-reveal="${esc(item.id)}">${shown!==undefined?'隐藏':'显示'}</button><button type="button" data-pw-copy="${esc(item.id)}">复制</button><button type="button" data-pw-edit="${esc(item.id)}" data-pw-origin="${esc(item.origin)}" data-pw-user="${esc(item.username||'')}">编辑</button><button type="button" class="danger" data-pw-del="${esc(item.id)}">删除</button></div></div>`;
    }).join('')||'<div class="browser-records-empty">暂无已保存的网站密码</div>';
    const neverSec=$('passwords-never-section');
    if(neverSec){
      neverSec.hidden=!neverList.length;
      $('passwords-never-list').innerHTML=neverList.map(n=>`<div class="browser-record"><div class="browser-record-open"><span class="browser-record-title">${esc(n.origin)}</span><span class="browser-record-url">已设为永不保存密码</span></div><button type="button" data-pw-del="${esc(n.id)}">移除</button></div>`).join('');
    }
  }catch{}
}
if($('passwords-search'))$('passwords-search').oninput=()=>{clearTimeout(passwordsSearchTimer);passwordsSearchTimer=setTimeout(()=>void loadPasswords(),200);};
if($('password-add-btn'))$('password-add-btn').onclick=()=>{
  $('password-dialog-title').textContent='添加密码';
  $('pw-edit-id').value='';$('pw-edit-origin').value='';$('pw-edit-username').value='';$('pw-edit-password').value='';
  $('password-dialog').showModal();
};
if($('pw-dialog-cancel'))$('pw-dialog-cancel').onclick=()=>$('password-dialog').close();
if($('password-dialog-form'))$('password-dialog-form').onsubmit=async e=>{
  e.preventDefault();
  try{
    await act('login.save',{id:$('pw-edit-id').value||undefined,origin:$('pw-edit-origin').value,username:$('pw-edit-username').value,password:$('pw-edit-password').value});
    $('password-dialog').close();revealedPasswords.clear();await loadPasswords();toast('密码已保存');
  }catch{}
};
if($('passwords-page'))$('passwords-page').addEventListener('click',async e=>{
  const rev=e.target.closest('[data-pw-reveal]');
  if(rev){
    const id=rev.dataset.pwReveal;
    if(revealedPasswords.has(id)){revealedPasswords.delete(id);await loadPasswords();return;}
    try{const pw=await call('login.reveal',{id});revealedPasswords.set(id,pw);await loadPasswords();}catch{}
    return;
  }
  const cpy=e.target.closest('[data-pw-copy]');
  if(cpy){
    try{const pw=revealedPasswords.get(cpy.dataset.pwCopy)??await call('login.reveal',{id:cpy.dataset.pwCopy});await navigator.clipboard.writeText(pw);toast('密码已复制到剪贴板');}catch{}
    return;
  }
  const edt=e.target.closest('[data-pw-edit]');
  if(edt){
    const id=edt.dataset.pwEdit;
    const pw=revealedPasswords.get(id)??await call('login.reveal',{id}).catch(()=>'');
    $('password-dialog-title').textContent='编辑密码';
    $('pw-edit-id').value=id;$('pw-edit-origin').value=edt.dataset.pwOrigin||'';$('pw-edit-username').value=edt.dataset.pwUser||'';$('pw-edit-password').value=pw;
    $('password-dialog').showModal();
    return;
  }
  const del=e.target.closest('[data-pw-del]');
  if(del){await act('login.remove',{id:del.dataset.pwDel});revealedPasswords.delete(del.dataset.pwDel);await loadPasswords();}
});
const clearDataDialog=$('clear-data-dialog'),clearDataForm=$('clear-data-form');
const clearDataOptions=[...clearDataForm.querySelectorAll('input[type=checkbox]')];
const clearDataInputs=[...clearDataForm.querySelectorAll('input')];
const clearDataSubmit=$('clear-data-run'),clearDataCancel=$('clear-data-cancel'),clearDataError=$('clear-data-error');
let clearingData=false;
function updateClearDataSubmit(){
  clearDataSubmit.disabled=clearingData||!clearDataOptions.some(input=>input.checked);
}
$('clear-data-open').onclick=()=>{
  clearDataError.hidden=true;
  updateClearDataSubmit();
  clearDataDialog.showModal();
  clearDataForm.querySelector('input[name=range]:checked')?.focus();
};
clearDataCancel.onclick=()=>clearDataDialog.close();
clearDataDialog.oncancel=event=>{if(clearingData)event.preventDefault();};
clearDataForm.onchange=()=>{clearDataError.hidden=true;updateClearDataSubmit();};
clearDataForm.onsubmit=async event=>{
  event.preventDefault();
  if(clearingData||clearDataSubmit.disabled)return;
  const args={range:clearDataForm.elements.range.value};
  for(const input of clearDataOptions)args[input.name]=input.checked;
  clearingData=true;
  clearDataError.hidden=true;
  for(const input of clearDataInputs)input.disabled=true;
  clearDataCancel.disabled=true;
  clearDataSubmit.textContent='正在清除…';
  updateClearDataSubmit();
  try{
    await api.invoke('browser.clearData',args);
    revealedPasswords.clear();
    clearDataDialog.close();
    toast('浏览数据已清理');
    await refresh();
  }catch(error){
    clearDataError.textContent=error.message.replace(/^Error invoking remote method '[^']+': Error: /,'');
    clearDataError.hidden=false;
  }finally{
    clearingData=false;
    for(const input of clearDataInputs)input.disabled=false;
    clearDataCancel.disabled=false;
    clearDataSubmit.textContent='清除数据';
    updateClearDataSubmit();
    if(clearDataDialog.open)clearDataSubmit.focus();
  }
};
let certErrorKey='';
$('search-form').onsubmit=e=>{e.preventDefault();act('navigate',{url:$('search').value});};
$('back').onclick=()=>act('navigation',{action:'back'});$('forward').onclick=()=>act('navigation',{action:'forward'});$('reload').onclick=()=>act('navigation',{action:state.tabs.find(t=>t.id===state.active)?.loading?'stop':'reload'});$('reload').oncontextmenu=e=>{e.preventDefault();void act('navigation.menu');};$('retry').onclick=()=>act('navigation',{action:'reload'});
$('cert-back').onclick=()=>void act('cert.back',{tabId:state?.active??''});
$('cert-advanced').onclick=()=>{const next=$('cert-details').hidden;$('cert-details').hidden=!next;$('cert-advanced').setAttribute('aria-expanded',String(next));};
$('cert-proceed').onclick=()=>void act('cert.proceed',{tabId:state?.active??''});
$('ai-toggle').onclick=()=>{if(state?.aiFloating)void act('ai.float',{open:true});else void act('side',{open:!state?.side});};$('start-ai').onclick=()=>{if(state?.aiFloating)void act('ai.float',{open:true});else void act('side',{open:true});};$('ai-popout').onclick=()=>act('ai.float',{open:!isAiFloat,dock:isAiFloat});$('ai-float-pin').onclick=()=>act('ai.float.pin',{pinned:!state?.aiFloatPinned});$('ai-close').onclick=()=>isAiFloat?act('ai.float',{open:false,dock:false}):act('side',{open:false});
$('settings-toggle').onclick=()=>{const rect=$('settings-toggle').getBoundingClientRect();void act('browser.menu',{open:true,anchorRight:Math.round(rect.right)});};
document.querySelectorAll('[data-section]').forEach(b=>b.onclick=()=>{
  closeCredentialEditors();section=b.dataset.section;
  const active=state?.tabs?.find(t=>t.id===state.active);
  if(active?.url?.startsWith('dv://settings'))void act('navigate',{url:`dv://settings/${section}`});
  else render();
});document.querySelectorAll('[data-open]').forEach(b=>b.onclick=()=>act('navigate',{url:b.dataset.open}));
$('model-add').onclick=()=>editModel();$('mcp-add').onclick=()=>editMCP();
document.querySelectorAll('[data-cancel]').forEach(b=>b.onclick=()=>{closeCredentialEditor(b.dataset.cancel);});
$('model-form').onsubmit=async e=>{
  e.preventDefault();
  const form=$('model-form'),editor=credentialEditors['model-form'],submit=form.querySelector('[type="submit"]');
  if(editor.loading||editor.saving)return;
  const id=$('model-id').value;
  const value={id,name:$('model-name').value,baseURL:$('model-base').value,model:$('model-name-id').value,contextWindow:Number($('model-context').value||DEFAULT_CONTEXT_WINDOW),reasoningEffort:$('model-reasoning').value};
  if(!id||editor.changed&&$('model-key').value)value.key=$('model-key').value;
  editor.saving=true;if(submit)submit.disabled=true;
  try{modelChoice=await call('model.save',{value});closeCredentialEditor('model-form');toast('模型配置已保存');void refresh();}catch{}finally{editor.saving=false;if(submit)submit.disabled=false;}
};
$('mcp-form').onsubmit=async e=>{
  e.preventDefault();
  const form=$('mcp-form'),editor=credentialEditors['mcp-form'],submit=form.querySelector('[type="submit"]');
  if(editor.loading||editor.saving)return;
  editor.saving=true;if(submit)submit.disabled=true;
  try{
    const value={id:$('mcp-id').value,name:$('mcp-name').value,type:$('mcp-type').value,command:$('mcp-command').value,
      args:JSON.parse($('mcp-args').value||'[]'),url:$('mcp-url').value,enabled:$('mcp-enabled').checked};
    const input=$('mcp-secrets').value.trim();
    if(input&&editor.changed)value.secrets=JSON.parse(input);
    const save=async()=>{
      await call('mcp.save',{value});
      closeCredentialEditor('mcp-form');
      toast('MCP 配置已保存');
    };
    const service=state.settings.mcp.find(m=>m.id===value.id);
    const secrets=value.secrets;
    if(service?.hasSecrets&&secrets&&typeof secrets==='object'&&!Array.isArray(secrets)&&!Object.keys(secrets).length){
      await confirmSettingsChange('清空 MCP 凭据？',`「${service.name}」保存的环境变量或 HTTP 请求头将被清除，表单中的其他修改也会保存。`,'清空并保存',save);
    }else await save();
  }catch(error){toast(error.message);}finally{editor.saving=false;if(submit)submit.disabled=false;}
};
const credentialServer=()=>state.settings.mcp.find(server=>server.id===$('builtin-credential-form').dataset.serverId);
$('builtin-credential-form').onsubmit=e=>{
  e.preventDefault();
  if(credentialEditors['builtin-credential-form'].loading)return;
  const token=$('builtin-token').value.trim(),server=credentialServer();
  if(server&&token)void saveBuiltinCredential(server,token);
};
$('builtin-credential-clear').onclick=()=>{
  const server=credentialServer();
  if(server)void confirmSettingsChange(`清除 ${server.name} 令牌？`,`将清除本地保存的令牌，并停用内置 ${server.name} 服务。`,'清除令牌',()=>saveBuiltinCredential(server,''));
};
$('skill-import').onclick=()=>act('skill.import');
const DOWNLOAD_RING_C=75.4;
function renderDownloads(){
  const list=state?.downloads??[];
  $('downloads-toggle').setAttribute('aria-expanded',String(!!state?.downloadsOpen));
  if(!list.length){$('downloads-ring').hidden=true;$('downloads-dot').hidden=true;return;}
  const progressing=list.filter(item=>item.state==='progressing'),active=progressing.length>0;
  const totalBytes=progressing.reduce((sum,item)=>sum+(item.totalBytes>0?item.totalBytes:0),0);
  const receivedBytes=progressing.reduce((sum,item)=>sum+(item.totalBytes>0?item.receivedBytes:0),0);
  const hasKnownRing=active&&totalBytes>0;
  $('downloads-ring').hidden=!hasKnownRing;
  if(hasKnownRing){const ratio=Math.max(0,Math.min(1,receivedBytes/totalBytes));$('downloads-ring-fill').style.strokeDashoffset=(DOWNLOAD_RING_C*(1-ratio)).toFixed(2);}
  $('downloads-dot').hidden=!(active&&!hasKnownRing);
}
$('downloads-toggle').onclick=()=>{const rect=$('downloads-toggle').getBoundingClientRect();void act('downloads.toggle',{open:!state?.downloadsOpen,anchorRight:Math.round(rect.right)});};
document.addEventListener('pointerdown',e=>{if(state?.downloadsOpen&&!e.target.closest('.downloads-picker'))void act('downloads.toggle',{open:false});});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!document.querySelector('dialog[open]')&&state?.downloadsOpen){void act('downloads.toggle',{open:false});$('downloads-toggle').focus();}});
document.addEventListener('click',async e=>{const b=e.target.closest('button');if(!b)return;const d=b.dataset;
  if(b.hasAttribute('data-filesystem-choose')||b.hasAttribute('data-filesystem-open')){
    b.disabled=true;try{await call(b.hasAttribute('data-filesystem-choose')?'filesystem.choose':'filesystem.open');await refresh();}catch{}finally{b.disabled=false;}return;
  }
  if(d.mcpClassify){await act('mcp.tools.classify',{id:d.mcpClassify,name:d.toolName,fingerprint:d.fingerprint,classification:d.classification,all:d.all==='true',tools:d.toolSnapshot?JSON.parse(d.toolSnapshot):undefined});return;}
  if(d.modelEdit)editModel(d.modelEdit);if(d.mcpEdit)editMCP(d.mcpEdit);if(d.builtinCredentialEdit)editBuiltinCredential(d.builtinCredentialEdit);
  if(d.skillService){
    const server=state.settings.mcp.find(item=>item.id===d.skillService);
    section='mcp';render();
    if(server?.package?.credentialLabel&&!server.hasSecrets)editBuiltinCredential(server.id);
  }
  if(d.skillDirectory)await act('skill.openDirectory',{id:d.skillDirectory,source:d.skillSource??'external'});
  const removal=settingsRemovals.find(({flag})=>d[flag]);
  if(removal){
    const id=d[removal.flag],item=state.settings[removal.list].find(config=>config.id===id);
    if(item)await confirmSettingsChange(removal.title,`「${item.name}」${removal.effect}`,'确认移除',()=>act(removal.method,{id}));
    return;
  }
  for(const [key,method] of [['skillToggle','skill.toggle'],['mcpToggle','mcp.toggle']])if(d[key])await act(method,{id:d[key],enabled:d.enabled==='true'});
  if(d.modelTest||d.mcpTest){b.disabled=true;toast('正在测试连接…');try{const result=await call(d.modelTest?'model.test':'mcp.test',{id:d.modelTest||d.mcpTest});toast('连接成功'+(typeof result==='string'?'：'+result:''));}catch{}finally{b.disabled=false;}}
  if(d.chat){await selectChat(d.chat);showHistory(false);render();scrollMessagesToBottom();}
  if(d.toggleChat){if(historySelected.has(d.toggleChat))historySelected.delete(d.toggleChat);else historySelected.add(d.toggleChat);renderHistory();}
  if(d.historyMenu){historyMenu=historyMenu===d.historyMenu?'':d.historyMenu;renderHistory();const row=[...document.querySelectorAll('[data-history-menu]')].find(b=>b.dataset.historyMenu===d.historyMenu);(row?.closest('.history-item').querySelector('[role="menuitem"]')??row)?.focus();}
  if(d.pinChat){try{await call('chat.pin',{id:d.pinChat,pinned:d.pinned==='true'});await resetHistory();}catch{}}
  if(d.deleteChat){
    const id=d.deleteChat;
    historyMenu='';renderHistory();
    const trigger=()=>[...$('history-list').querySelectorAll('[data-history-menu]')].find(button=>button.dataset.historyMenu===id);
    void confirmHistoryDelete('删除对话？','这将删除该对话及其执行记录，无法恢复。',trigger,async expectedProfileId=>{
      await call('chat.remove',{id,expectedProfileId});
      if(chatId===id)showChat('');
      await resetHistory();await refresh();
    });
    return;
  }
  if('historyMore' in d&&historyLoadingMode!=='more'&&historyCursor){try{await loadHistory('more');}catch{}}
  if('messagesMore' in d&&currentChat){const id=chatId,selection=selectionRevision,page=await call('chat.get',{id,messageBefore:currentChat.messages.nextCursor});if(selection===selectionRevision&&currentChat?.id===id&&page){currentChat.messages={items:[...page.messages.items,...currentChat.messages.items].filter((v,i,a)=>a.findIndex(n=>n._position===v._position)===i),nextCursor:page.messages.nextCursor};currentChat.turnRuns=[...(page.turnRuns??[]),...(currentChat.turnRuns??[])].filter((r,i,a)=>a.findIndex(x=>x.runId===r.runId)===i);currentChat.linkedTraces=mergeLinkedTraces(currentChat.linkedTraces,page.linkedTraces);scheduleMessages();}}
  if(d.prompt){$('prompt').value=d.prompt;$('prompt').focus();renderComposer();}if('configure'in d)openSettings();
  if(d.permit&&state.permission)await act('permission',{id:state.permission.id,choice:d.permit});
  if(d.artifactPreview){await act('tab.new',{url:d.artifactPreview});return;}
  if(d.artifactOpen){await call('artifact.open',{chatId:d.artifactChat||chatId,name:d.artifactOpen}).catch(()=>{});return;}
  if(d.artifactReveal){await call('artifact.reveal',{chatId:d.artifactChat||chatId,name:d.artifactReveal}).catch(()=>{});return;}
  if(d.artifactSave){await call('artifact.saveCopy',{chatId:d.artifactChat||chatId,name:d.artifactSave}).catch(()=>{});return;}
  if(d.todoToggle){
    const run=runningChat();
    if(run?.runId===todoRunId&&run&&todoPanel.contains(b)){
      todoCollapsed=!todoCollapsed;
      renderTodoPanel(run);
      scheduleMessages();
    }
    return;
  }
  if(d.planApprove||d.planReject){
    const runId=d.planApprove||d.planReject;
    const run=runningChat();
    const feedbackInput=todoPanel.querySelector('.plan-feedback');
    if(run?.runId!==runId||todoRunId!==runId||run.plan?.status!=='pending'||!todoPanel.contains(b)||!feedbackInput)return;
    const actions=b.parentElement;
    const approved=Boolean(d.planApprove),feedback=feedbackInput.value.trim();
    for(const button of actions.children)button.disabled=true;
    try{
      await call('run.plan.confirm',{runId,approved,...(feedback||!approved?{feedback}:{})});
      await refresh();
    }catch{}finally{for(const button of actions.children)button.disabled=false;}
    return;
  }
  if(d.interactionStep!==undefined){
    const card=$('interaction-card');const targetStep=Number(d.interactionStep);
    if(interactionWizard&&card&&Number.isInteger(targetStep)&&targetStep>=0&&targetStep<interactionWizard.questions.length){
      saveWizardStep(card);
      interactionWizard.step=targetStep;
      renderAskUserStep(card);
    }
    return;
  }
  if(d.interactionPrev){
    const card=$('interaction-card');
    if(interactionWizard&&card&&interactionWizard.step>0){
      saveWizardStep(card);
      interactionWizard.step-=1;
      renderAskUserStep(card);
    }
    return;
  }
  if(d.interactionNext){
    const card=$('interaction-card');
    if(interactionWizard&&card){
      saveWizardStep(card);
      if(!isWizardAnswerFilled(interactionWizard.answers[interactionWizard.step])){
        renderAskUserStep(card,true);
        return;
      }
      if(interactionWizard.step<interactionWizard.questions.length-1){
        interactionWizard.step+=1;
        renderAskUserStep(card);
      }
    }
    return;
  }
  if(d.interactionSubmit){
    const run=runningChat();const card=$('interaction-card');
    if(run&&card){
      let answers;
      if(interactionWizard&&interactionWizard.id===d.interactionSubmit){
        saveWizardStep(card);
        const firstEmpty=interactionWizard.answers.findIndex(ans=>!isWizardAnswerFilled(ans));
        if(firstEmpty>=0){
          interactionWizard.step=firstEmpty;
          renderAskUserStep(card,true);
          return;
        }
        answers=interactionWizard.answers;
      }else{
        const blocks=[...card.querySelectorAll('.interaction-question-block')];
        answers=blocks.map(block=>({
          questionId:block.dataset.questionId||'',
          selectedIds:[...block.querySelectorAll('input[type="radio"]:checked, input[type="checkbox"]:checked')].map(el=>el.value),
          customText:block.querySelector('.interaction-custom')?.value??'',
        }));
      }
      b.disabled=true;
      const response=answers.length===1?{answers,selectedIds:answers[0].selectedIds,customText:answers[0].customText}:{answers};
      try{await call('run.interaction.respond',{runId:run.runId,interactionId:d.interactionSubmit,response});await refresh();}catch{}finally{b.disabled=false;}
    }
  }
  if(d.handoffResume){
    const run=runningChat();
    if(run){b.disabled=true;try{await call('run.interaction.respond',{runId:run.runId,interactionId:d.handoffResume,response:{resumed:true}});await refresh();}catch{}finally{b.disabled=false;}}
  }
  if(d.interactionSkip){
    const run=runningChat();
    if(run){b.disabled=true;try{await call('run.interaction.respond',{runId:run.runId,interactionId:d.interactionSkip,response:{cancelled:true,skipStep:true}});await refresh();}catch{}finally{b.disabled=false;}}
  }
  if(d.interactionStop){
    const run=runningChat();
    if(run){b.disabled=true;try{await call('chat.stop',{runId:run.runId});await refresh();}catch{}finally{b.disabled=false;}}
  }
});
todoPanel.addEventListener('input',e=>{
  const input=e.target.closest('.plan-feedback');
  if(!input)return;
  const rejectBtn=input.closest('.todo-panel')?.querySelector('[data-plan-reject]');
  if(rejectBtn)rejectBtn.textContent=input.value.trim()?'按意见修改':'取消';
});
if($('user-handoff-btn'))$('user-handoff-btn').onclick=async()=>{
  const run=runningChat();if(!run)return;
  const btn=$('user-handoff-btn');
  btn.disabled=true;
  try{await call('run.handoff.start',{runId:run.runId});await refresh();}catch{}finally{btn.disabled=false;}
};
// Markdown links are rendered as anchors; keep their navigation inside the browser.
document.addEventListener('click',e=>{const link=e.target.closest('a');if(link){e.preventDefault();if(/^https?:/.test(link.href))act('navigate',{url:link.href});}});
$('chat-new').onclick=async()=>{try{showChat(await call('chat.new'));modelChoice=state.settings.selectedModel;if(!$('history').hidden)showHistory(false);await refresh();}catch{}};
$('chat-history').onclick=()=>{showHistory(true);void resetHistory().catch(()=>{});};
$('history-back').onclick=()=>showHistory(false);
async function confirmHistoryDelete(title,detail,trigger,onConfirm){
  if(historyDeletePending)return;
  historyDeletePending=true;
  const expectedProfileId=state.profile?.id??'';
  const dialog=$('history-delete');
  try{
    let confirmed;
    if(isAiFloat){
      $('history-delete-title').textContent=title;$('history-delete-text').textContent=detail;
      dialog.returnValue='cancel';
      dialog.showModal();
      await new Promise(resolve=>dialog.addEventListener('close',resolve,{once:true}));
      confirmed=dialog.returnValue==='delete';
    }else{
      confirmed=await call('history.confirm.delete',{title,detail,expectedProfileId});
    }
    if(confirmed&&(state.profile?.id??'')===expectedProfileId)await onConfirm(expectedProfileId);
  }catch{
    // call() reports application errors.
  }finally{
    historyDeletePending=false;
    if($('history').checkVisibility()){
      const button=typeof trigger==='function'?trigger():trigger;
      const target=button?.isConnected&&!button.disabled&&button.checkVisibility()?button:$('history-search');
      target.focus({preventScroll:true});
    }
  }
}
$('history-batch').onclick=()=>{historyBatchMode=true;historyMenu='';historySelected.clear();renderHistory();};
$('history-batch-cancel').onclick=()=>{historyBatchMode=false;historySelected.clear();renderHistory();};
$('history-select-all').onchange=e=>{
  const runningIds=new Set((state?.runs??(state?.running?[state.running]:[])).map(r=>r.chatId).filter(Boolean));
  if(e.target.checked){for(const c of chatItems)if(!runningIds.has(c.id))historySelected.add(c.id);}
  else historySelected.clear();
  renderHistory();
};
$('history-list').onchange=e=>{
  const box=e.target.closest('[data-check-chat]');
  if(!box)return;
  if(box.checked)historySelected.add(box.dataset.checkChat);else historySelected.delete(box.dataset.checkChat);
  renderHistory();
};
$('history-delete-selected').onclick=()=>{
  const ids=[...historySelected];
  if(!ids.length)return;
  void confirmHistoryDelete(`删除选中的 ${ids.length} 条对话？`,'这将删除所选对话及其执行记录，无法恢复。',$('history-delete-selected'),async expectedProfileId=>{
    const removed=await call('chat.removeMany',{ids,expectedProfileId});
    if(ids.includes(chatId))showChat('');
    historySelected.clear();historyBatchMode=false;await resetHistory();await refresh();toast(`已删除 ${removed} 条对话`);
  });
};
$('history-delete-all').onclick=()=>{
  if($('history-delete-all').disabled)return;
  const scope=state.incognito?'此无痕窗口':'当前身份';
  void confirmHistoryDelete(`清空${scope}的历史对话？`,`这将删除${scope}的所有历史对话及其执行记录，无法恢复。`,$('history-delete-all'),async expectedProfileId=>{
    await call('chat.removeMany',{all:true,expectedProfileId});
    showChat('');historySelected.clear();historyBatchMode=false;await resetHistory();await refresh();toast(`已清空${scope}的历史对话`);
  });
};
$('history-search').oninput=()=>{clearTimeout(historyTimer);historyQuery=$('history-search').value.trim();historyRevision++;historyExpanded=false;historyCursor=null;chatItems=[];historyMenu='';historyLoading=true;renderHistory();historyTimer=setTimeout(()=>void resetHistory().catch(()=>{}),200);};
document.addEventListener('click',e=>{if(historyMenu&&!e.target.closest('.history-item')){historyMenu='';renderHistory();}});
document.addEventListener('keydown',e=>{const menu=e.target.closest('.history-menu');if(menu&&['ArrowDown','ArrowUp','Home','End'].includes(e.key)){e.preventDefault();const items=[...menu.querySelectorAll('button:not(:disabled)')],index=items.indexOf(document.activeElement);items[e.key==='Home'?0:e.key==='End'?items.length-1:(index+(e.key==='ArrowDown'?1:-1)+items.length)%items.length]?.focus();}});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!$('history').hidden&&!document.querySelector('dialog[open]')){if(historyMenu){const id=historyMenu;historyMenu='';renderHistory();[...document.querySelectorAll('[data-history-menu]')].find(b=>b.dataset.historyMenu===id)?.focus();}else showHistory(false);}});
$('prompt').oninput=()=>{
  const command=$('prompt').value.trimStart().match(/^\/\S+(?=\s)/)?.[0].toLowerCase();
  if(command&&state?.builtinSkills?.some(skill=>skill.id!==selectedSkill?.id&&skill.command.toLowerCase()===command))selectedSkill=null;
  slashPicker.update();tabPicker.update();renderComposer();
};
$('add-shared-tab').onclick=()=>{slashPicker.close();if(tabPicker.isOpen())tabPicker.close();else tabPicker.show('');};
$('remove-selected-skill').onclick=()=>{selectedSkill=null;renderComposer();$('prompt').focus();};
$('chat-form').onsubmit=async e=>{
  e.preventDefault();if(slashPicker.isOpen()||tabPicker.isOpen())return;
  const mode=modeCommand($('prompt').value);
  if(mode){if(!runningChat()&&!compacting&&composer.phase()!=='submitting'){$('prompt').value='';selectExecMode(mode);}return;}
  try{await composer.send();}catch{}
};
$('prompt').onkeydown=e=>{
  if(tabPicker.handleKey(e))return;
  if(slashPicker.handleKey(e))return;
  if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();$('chat-form').requestSubmit();}
};
$('stop').onclick=async()=>{try{await composer.stop();}catch{}};
api.onEvent(event=>{
  if(event.type==='history-confirmation-cancel'){
    const dialog=$('history-delete');
    if(dialog.open)dialog.close('cancel');
    return;
  }
  if(event.type==='window-state'){
    windowRevision++;windowMaximized=!!event.maximized;
    if(state)state.window={maximized:windowMaximized};
    renderWindow();
  }else if(event.type==='error')toast(event.message);
  else if(event.type==='focus-address'){$('url').focus();$('url').select();}
  else if(event.type==='omnibox-preview'){$('url').value=event.url??'';}
  else if(event.type==='bookmark-toggle'){void openBookmarkPopover();}
  else if(event.type==='open-downloads'){const rect=$('downloads-toggle').getBoundingClientRect();void act('downloads.toggle',{open:true,anchorRight:Math.round(rect.right)});}
  else if(event.type==='zoom'){toast(`页面缩放 ${Math.round((event.factor||1)*100)}%`);}
  else if(event.type==='side-width'){if(!isAiFloat&&Number.isFinite(event.width))applySideWidth(event.width);}
  else if(event.type==='side-resize-end'){
    sideDragging=false;
    document.body.classList.remove('ai-resizing');
    if(!isAiFloat&&Number.isFinite(event.width))applySideWidth(event.width,{save:!!event.save});
  }
  else if(event.type==='ask-ai'){
    void (async()=>{
      await refresh();
      if(event.tabId&&state?.active&&event.tabId!==state.active)return;
      if(!$('history').hidden)showHistory(false);
      const prompt=$('prompt');
      if(typeof event.text==='string'&&event.text){
        prompt.value=event.text;
        renderComposer();
      }
      requestAnimationFrame(()=>{
        prompt.focus();
        const len=prompt.value.length;
        prompt.setSelectionRange(len,len);
      });
    })();
  }
  else if(event.type==='delta'){
    if(event.chatId!==chatId||(!event.content&&!event.reasoning&&!event.phase))return;
    if(streamRun?.runId!==event.runId)streamRun={chatId,runId:event.runId,messages:new Map()};
    if(event.phase){
      streamRun.phase=event.phase;
      streamRun.messageIndex=event.messageIndex;
      streamRun.modelRequestId=event.modelRequestId;
    }
    if(event.content||event.reasoning){
      const first=!streamRun.messages.has(event.messageIndex);
      streamRun.messages.set(event.messageIndex,{runId:event.runId,reasoningElapsedMs:event.reasoningElapsedMs??0,content:event.content??'',...(typeof event.reasoning==='string'?{reasoning:event.reasoning}:{}),...(event.reasoningStatus?{reasoningStatus:event.reasoningStatus}:{})});
      const last=currentChat?.messages.items.at(-1);
      if(first&&(!last||event.messageIndex>last._position+1))void refresh();
    }
    else if(event.reasoningStatus&&streamRun.messages.has(event.messageIndex))streamRun.messages.get(event.messageIndex).reasoningStatus=event.reasoningStatus;
    streamRevision++;
    scheduleMessages();
  }else void refresh();
});
const sideResizer=$('ai-panel-resizer');
if(sideResizer&&!isAiFloat){
  let sideDrag=null,resizing=false,queuedWidth=null;
  const flushResize=()=>{
    if(resizing||queuedWidth===null||!sideDrag)return;
    const width=queuedWidth;
    queuedWidth=null;
    resizing=true;
    void api.invoke('side.resize',{width}).then(effective=>{
      if(sideDrag&&Number.isFinite(effective))applySideWidth(effective);
    }).catch(()=>{}).finally(()=>{
      resizing=false;
      if(queuedWidth!==null&&sideDrag)flushResize();
    });
  };
  const endDrag=(cancel=false)=>{
    if(!sideDrag)return;
    const {pointerId,startWidth,currentWidth}=sideDrag;
    sideDrag=null;
    sideDragging=false;
    queuedWidth=null;
    document.body.classList.remove('ai-resizing');
    try{sideResizer.releasePointerCapture(pointerId);}catch{}
    const finalWidth=cancel?startWidth:currentWidth;
    applySideWidth(finalWidth,{save:!cancel});
    void act('side.resize.end',{width:finalWidth,cancel});
  };
  sideResizer.addEventListener('pointerdown',event=>{
    if(event.button!==0||$('ai-panel').hidden)return;
    event.preventDefault();
    const currentWidth=Math.round($('ai-panel').getBoundingClientRect().width)||clampSideWidth(sideWidth);
    sideDragging=true;
    sideDrag={pointerId:event.pointerId,startX:event.clientX,startWidth:currentWidth,currentWidth};
    document.body.classList.add('ai-resizing');
    try{sideResizer.setPointerCapture(event.pointerId);}catch{}
    void act('side.resize.start',{startScreenX:event.screenX,startWidth:currentWidth});
  });
  sideResizer.addEventListener('pointermove',event=>{
    if(!sideDrag||event.pointerId!==sideDrag.pointerId)return;
    const next=clampSideWidth(sideDrag.startWidth+(sideDrag.startX-event.clientX));
    sideDrag.currentWidth=next;
    queuedWidth=next;
    flushResize();
  });
  sideResizer.addEventListener('pointerup',event=>{if(sideDrag&&event.pointerId===sideDrag.pointerId)endDrag(false);});
  sideResizer.addEventListener('pointercancel',event=>{if(sideDrag&&event.pointerId===sideDrag.pointerId)endDrag(true);});
  sideResizer.addEventListener('dblclick',()=>{applySideWidth(DEFAULT_SIDE_WIDTH,{sync:true,commit:true,save:true});});
  sideResizer.addEventListener('keydown',event=>{
    if(event.key==='Escape'&&sideDrag){event.preventDefault();endDrag(true);return;}
    if(event.key!=='ArrowLeft'&&event.key!=='ArrowRight')return;
    event.preventDefault();
    const delta=event.key==='ArrowLeft'?20:-20;
    applySideWidth((sideWidth||DEFAULT_SIDE_WIDTH)+delta,{sync:true,commit:true,save:true});
  });
  window.addEventListener('resize',()=>{if(!sideDragging)applySideWidth(sideWidth);});
}
await refresh();
if(!isAiFloat&&sideWidth!==DEFAULT_SIDE_WIDTH)void act('side.resize',{width:clampSideWidth(sideWidth)});
if(state.development){
  const restored=await call('dev.restore');
  if(restored){
    $('prompt').value=typeof restored.draft==='string'?restored.draft:'';
    if(state.settings.models.some(m=>m.id===restored.modelId))modelChoice=restored.modelId;
    render();
  }
  await call('dev.ready');
}
