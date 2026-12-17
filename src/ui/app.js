import {askUserHTML,isAnswerFilled,saveAnswer,submitAnswer,createDrafts,updateSubmission} from './ask-user.js';
import {escapeHTML as esc} from './html.js';
import { marked } from './vendor/marked.esm.js';
import DOMPurify from './vendor/purify.es.mjs';
import {icon,mountIcons} from './icons.js';
import {createComposer} from './composer.js';
import {createModelPicker} from './model-picker.js';
import {createApprovalPicker} from './approval-picker.js';
import {createModeIndicator,normalizeExecMode,modeCommand} from './mode-picker.js';
import {createToolsView} from './tools-view.js';
import {skillQuery} from './skill-picker.js';
import {createSlashPicker} from './slash-picker.js';
import {createTabPicker,MAX_SHARED_TABS,tabOrigin} from './tab-picker.js';
import {createResponseTimer} from './response-timing.js';
import {createMessageProcess,mergeLinkedTraces} from './message-process.js';
import {createTurnView} from './turn-view.js';
import {currentModelPhase,recentToolActivity,toolOperation,traceStatus} from './activity-view.js';
import {createChatImages} from './chat-images.js';
import {patchTodoPanel} from './task-panels.js';
import {createArtifactWorkspace} from './artifact-workspace.js';
import {createSideResizer} from './side-resizer.js';
import {createContextMeter} from './context-meter.js';
import {createHistorySidebar} from './history-sidebar.js';
import {createSettingsView} from './settings-view.js';
import {createBrowserPopovers} from './browser-popovers.js';
mountIcons();
const api=window.agentBrowser,$=id=>document.getElementById(id);
const isAiFloat=new URLSearchParams(location.search).get('mode')==='ai-float';
if(isAiFloat){document.body.classList.add('ai-float');document.title='AI 助手';}
const toolsView=createToolsView($('section-tools'));
let currentChat=null;
let state,chatId='',section='models',modelChoice='',execMode=normalizeExecMode(localStorage.getItem('dv.execMode')),toastTimer,refreshPromise=null,refreshAgain=false;
const sideResizer=createSideResizer({$,isAiFloat,act:(method,args={})=>act(method,args),api});
const contextMeter=createContextMeter({$,getState:()=>state,getCurrentChat:()=>currentChat,getModelChoice:()=>modelChoice,getChatId:()=>chatId,runningChat:()=>runningChat(),call:(method,args={})=>call(method,args),refresh:()=>refresh(),renderComposer:()=>renderComposer(),toast:text=>toast(text)});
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
  artifactWorkspace.sync(id);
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
  if(runningChat()||contextMeter.isCompacting()||composer.phase()==='submitting')return;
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
  getState:()=>({mode:execMode,busy:!!runningChat()||contextMeter.isCompacting()||composer.phase()==='submitting',contextPercent:contextMeter.getUsage().pct}),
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
function selectedModelEntry(){return state?.settings?.models?.find(m=>m.id===modelChoice)??null;}
function hasUsableModelKey(){return Boolean(selectedModelEntry()?.hasKey);}
const composer=createComposer({
  status:()=>({ready:state?.backend?.status==='ready'&&!contextMeter.isCompacting()&&!chatImages.busy(),running:!!runningChat(),hasModel:hasUsableModelKey()}),
  hasAttachments:()=>chatImages.ids().length>0,
  getText:()=>$('prompt').value,setText:text=>{$('prompt').value=text;},
  getFallbackText:()=>selectedSkill?.command??'',
  configure:()=>{openSettings('models');toast(state?.settings?.models?.length?'请先为模型配置 API Key':'请先添加模型连接');},changed:renderComposer,
  submit:async text=>{
    if(text.trim()==='/compact'){if(chatImages.ids().length){const msg='压缩命令不能附带图片，请移除图片后重试';toast(msg);throw new Error(msg);}await contextMeter.compact();return;}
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
    const usable=hasUsableModelKey();
    $('prompt').placeholder=usable?'问个问题，或让我帮你操作网页…':'请先在“设置 → 模型”中配置 API Key';
    reconcileSharedTabs();
    approvalPicker.render(state.settings.approvalMode??'approval');
    modePicker.render(execMode,!!runningChat()||contextMeter.isCompacting()||phase==='submitting');
    modelPicker.render(state.settings.models,modelChoice,!!runningChat()||contextMeter.isCompacting()||phase==='submitting'||state.backend?.status!=='ready');
    if(!state.side||state.settingsOpen){modelPicker.close(false);approvalPicker.close(false);slashPicker.close();tabPicker.close();}
  }
  renderSharedTabs();
  contextMeter.render();
  chatImages.render();
  const label=phase==='submitting'?'正在发送':stopping?'正在停止':showStop?'停止生成':phase==='offline'?'AI 后端未就绪':phase==='empty'?'输入消息后发送':'发送消息';
  button.dataset.phase=phase;button.title=label;button.setAttribute('aria-label',label);button.setAttribute('aria-busy',String(working));
  button.innerHTML=icon(working?'loading':showStop?'stop':'send',working?'icon-spin':'');
  scheduleMessages();
}
function markdown(text){return DOMPurify.sanitize(marked.parse(text??'',{breaks:true}),{FORBID_TAGS:['img','iframe','style','form','input','button'],FORBID_ATTR:['style']});}
const artifactWorkspace=createArtifactWorkspace($('ai-panel'),{
  request:call,
  renderMarkdown:text=>DOMPurify.sanitize(marked.parse(text,{breaks:true}),{
    ALLOWED_TAGS:['p','blockquote','pre','code','strong','em','ul','ol','li','table','thead','tbody','tr','th','td','h1','h2','h3','h4','h5','h6','hr','br','del'],
    ALLOWED_ATTR:[],ALLOW_DATA_ATTR:false,ALLOW_ARIA_ATTR:false,
  }),
});
const historySidebar=createHistorySidebar({
  $,getState:()=>state,getChatId:()=>chatId,showChat:id=>showChat(id),
  call:(method,args={})=>call(method,args),refresh:()=>refresh(),toast:text=>toast(text),isAiFloat,
  onBeforeOpen:()=>{modelPicker.close(false);approvalPicker.close(false);slashPicker.close();},
  onSelectChat:async id=>{await selectChat(id);render();scrollMessagesToBottom();}
});
const settingsView=createSettingsView({
  $,getState:()=>state,setSection:s=>{section=s;},
  call:(method,args={})=>call(method,args),act:(method,args={})=>act(method,args),api,
  refresh:()=>refresh(),toast:text=>toast(text),render:()=>render(),
  setModelChoice:m=>{modelChoice=m;}
});
const browserPopovers=createBrowserPopovers({
  $,isAiFloat,getState:()=>state,getSection:()=>section,
  call:(method,args={})=>call(method,args),act:(method,args={})=>act(method,args),api,
  refresh:()=>refresh(),toast:text=>toast(text),resetHistory:()=>historySidebar.reset(),
  confirmSettingsChange:(...args)=>settingsView.confirmSettingsChange(...args)
});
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
        if(historyProfileChanged)artifactWorkspace.close();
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
          await historySidebar.resetForProfile();
        }else await historySidebar.load();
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
  const SETTINGS_SECTIONS=['models','skills','mcp','tools','ai-general','browser','autofill','downloads','profiles'];
  const pageKind=active?.url==='dv://bookmarks'?'bookmarks':active?.url==='dv://history'?'history':active?.url==='dv://passwords'?'passwords':isInternal?'settings':'';
  if(pageKind==='settings'){
    const mapped=active.url.startsWith('dv://settings/')?active.url.slice('dv://settings/'.length):section;
    section=SETTINGS_SECTIONS.includes(mapped)?mapped:'models';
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
  browserPopovers.syncBrowserControls(pageKind);
  if(pageKind!=='settings')settingsView.closeCredentialEditors();
  if(enteredBookmarks)void browserPopovers.loadBookmarks();
  if(enteredHistory)void browserPopovers.loadBrowserHistory();
  if(enteredPasswords)void settingsView.loadPasswords();
  for(const id of SETTINGS_SECTIONS)$('section-'+id).hidden=id!==section;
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
  settingsView.renderSearchEngine(state.browserPrefs);
  settingsView.renderSearchProvider(state.browserPrefs);
  settingsView.renderModalPrefs(state.browserPrefs);
  settingsView.renderAutofillAndDownloadPrefs(state.browserPrefs);
  if(pageKind==='settings'&&section==='autofill')void settingsView.refreshAutofillCount();
  if(pageKind!=='settings'||section!=='browser')settingsView.closeSearchEnginePicker();
  if(pageKind!=='settings'||section!=='ai-general')settingsView.closeSearchProviderPicker();
  browserPopovers.renderProfiles();
  settingsView.renderSettings(renderTools);
  const chat=currentChat;
  const models=state.settings.models??[];
  if(!models.some(m=>m.id===modelChoice))modelChoice=models.some(m=>m.id===chat?.modelId)?chat.modelId:state.settings.selectedModel;
  if(!models.find(m=>m.id===modelChoice)?.hasKey){const usable=models.find(m=>m.hasKey);if(usable)modelChoice=usable.id;}
  historySidebar.render();
  scheduleMessages();
  if(slashPicker.isOpen())slashPicker.update();
  const activeRun=runningChat(),busy=!!activeRun;renderComposer();
  browserPopovers.renderDownloads();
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
messageBox.innerHTML=`<div class="welcome"></div>
  <button data-messages-more hidden>加载更早消息</button><button data-traces-more hidden>加载更早执行记录</button>
  <div class="message-list"></div>`;
const welcome=messageBox.querySelector('.welcome'),messageList=messageBox.querySelector('.message-list');
let renderedWelcomeMode='';
function renderWelcome(){
  const usable=hasUsableModelKey(),mode=usable?'ready':'missing-key';
  if(renderedWelcomeMode===mode)return;
  renderedWelcomeMode=mode;
  if(!usable){
    welcome.innerHTML=`<div class="welcome-icon">${icon('sparkle')}</div><h2>尚未配置 AI 模型密钥</h2><p>当前未检测到可用的模型 API Key，暂无法使用 AI 对话与智能任务。<br>请先前往“设置 → 模型”填写 API Key 后即可开始。</p><button class="suggestion welcome-configure-cta" data-configure>前往配置模型<span>${icon('plus')}</span></button>`;
    return;
  }
  welcome.innerHTML=`<div class="welcome-icon">${icon('sparkle')}</div><h2>你好，今天想探索什么？</h2><p>我可以和你聊聊，也可以阅读网页、<br>查找信息，或帮你完成页面上的操作。</p><button class="suggestion" data-prompt="总结当前网页的主要内容">总结当前网页<span>${icon('external')}</span></button><button class="suggestion" data-prompt="告诉我你能帮我做什么">看看你能做什么<span>${icon('external')}</span></button><button class="suggestion" data-configure>连接模型，开始对话<span>${icon('plus')}</span></button>`;
}
renderWelcome();
const moreMessages=messageBox.querySelector('[data-messages-more]');
const drafts=createDrafts();
let renderedChatId,renderedInteractionId='',interactionWizard=null;
function saveWizardStep(card){saveAnswer(card,interactionWizard);}
function isWizardAnswerFilled(answer){return isAnswerFilled(answer);}
function renderAskUserStep(card,highlightIncomplete=false){
  if(!interactionWizard||!card)return;
  card.innerHTML=askUserHTML(interactionWizard,highlightIncomplete);
  updateSubmission(card,interactionWizard);
  const target=highlightIncomplete?card.querySelector('.interaction-opt input, .interaction-custom'):card.querySelector('.interaction-question');
  target?.focus({preventScroll:!highlightIncomplete});
}
function renderInteractionCard(activeRun){
  const card=$('interaction-card');
  if(!card)return;
  const interaction=activeRun?.status==='waiting_user'?activeRun.pendingInteraction:null;
  const profile=state.activeProfileId??state.profile?.id??'';
  drafts.prune(profile,state.runs??(state.running?[state.running]:[]));
  if(interactionWizard&&interactionWizard.id!==interaction?.id)saveWizardStep(card);
  if(!interaction){card.hidden=true;card.innerHTML='';renderedInteractionId='';interactionWizard=null;return;}
  card.hidden=false;
  card.classList.toggle('is-ask-user',interaction.kind==='ask_user');
  if(renderedInteractionId===interaction.id)return;
  renderedInteractionId=interaction.id;
  if(interaction.kind==='ask_user'){
    const questions=Array.isArray(interaction.questions)&&interaction.questions.length?interaction.questions:[{id:'q_1',question:interaction.question??'',options:interaction.options??[],multiSelect:interaction.multiSelect,allowCustom:interaction.allowCustom}];
    interactionWizard=drafts.get(profile,activeRun,questions);
    renderAskUserStep(card);
    return;
  }
  interactionWizard=null;
  const siteText=interaction.origin||interaction.url||'当前目标网页';
  const viewTabBtn=interaction.tabId?`<button type="button" data-agent-view-tab="${esc(interaction.tabId)}">查看页面</button>`:'';
  card.innerHTML=`<strong>${interaction.userInitiated?'你已接管网页操作':'需要你接管网页操作'}</strong><div class="interaction-sub">${esc(interaction.reason??'请先在网页中完成人工操作后继续')}</div><pre>${esc(siteText)}${interaction.expectedState?`\n预期状态 ${esc(interaction.expectedState)}`:''}</pre><div class="interaction-note">接管期间代理暂停网页操作。归还控制权后，代理会重新核对页面。</div><div class="interaction-actions"><button type="button" data-interaction-stop="${esc(interaction.id)}">取消任务</button>${!interaction.userInitiated?`<button type="button" data-interaction-skip="${esc(interaction.id)}">跳过此步</button>`:''}${viewTabBtn}<button type="button" class="primary" data-handoff-resume="${esc(interaction.id)}">归还控制权</button></div>`;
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
  renderWelcome();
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
let certErrorKey='';
$('ai-toggle').onclick=()=>{if(state?.aiFloating)void act('ai.float',{open:true});else void act('side',{open:!state?.side});};$('start-ai').onclick=()=>{if(state?.aiFloating)void act('ai.float',{open:true});else void act('side',{open:true});};$('ai-popout').onclick=()=>act('ai.float',{open:!isAiFloat,dock:isAiFloat});$('ai-float-pin').onclick=()=>act('ai.float.pin',{pinned:!state?.aiFloatPinned});$('ai-close').onclick=()=>isAiFloat?act('ai.float',{open:false,dock:false}):act('side',{open:false});
document.addEventListener('click',async e=>{const b=e.target.closest('button');if(!b)return;const d=b.dataset;
  if(await settingsView.handleClick(b,d))return;
  if(await historySidebar.handleClick(d))return;
  if('messagesMore' in d&&currentChat){const id=chatId,selection=selectionRevision,page=await call('chat.get',{id,messageBefore:currentChat.messages.nextCursor});if(selection===selectionRevision&&currentChat?.id===id&&page){currentChat.messages={items:[...page.messages.items,...currentChat.messages.items].filter((v,i,a)=>a.findIndex(n=>n._position===v._position)===i),nextCursor:page.messages.nextCursor};currentChat.turnRuns=[...(page.turnRuns??[]),...(currentChat.turnRuns??[])].filter((r,i,a)=>a.findIndex(x=>x.runId===r.runId)===i);currentChat.linkedTraces=mergeLinkedTraces(currentChat.linkedTraces,page.linkedTraces);scheduleMessages();}}
  if(d.prompt){$('prompt').value=d.prompt;$('prompt').focus();renderComposer();}if('configure'in d)openSettings();
  if(d.permit&&state.permission)await act('permission',{id:state.permission.id,choice:d.permit});
  if(d.agentViewTab){await act('tab.select',{id:d.agentViewTab});return;}
  if(d.artifactPreview){await act('tab.new',{url:d.artifactPreview});return;}
  if(d.artifactRevise){artifactWorkspace.open(d.artifactChat||chatId,d.artifactRevise,b);return;}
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
      await call('run.plan.confirm',{runId,approved,revision:run.plan.revision,...(feedback||!approved?{feedback}:{})});
      await refresh();
    }catch{}finally{for(const button of actions.children)button.disabled=false;}
    return;
  }
  if(d.interactionRefresh){await refresh();return;}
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
      const response=answers.length===1?{answers,selectedIds:answers[0].selectedIds,customText:answers[0].customText}:{answers};
      const draft=interactionWizard;
      if(!draft||run.pendingInteraction?.id!==draft.id)return;
      const accepted=await submitAnswer(card,()=>api.invoke('run.interaction.respond',{runId:run.runId,interactionId:d.interactionSubmit,response}),draft);
      if(draft===interactionWizard)updateSubmission(card,draft);
      if(accepted)await refresh();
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
$('chat-new').onclick=async()=>{try{showChat(await call('chat.new'));modelChoice=state.settings.selectedModel;if(!$('history').hidden)historySidebar.show(false);await refresh();}catch{}};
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
  if(mode){if(!runningChat()&&!contextMeter.isCompacting()&&composer.phase()!=='submitting'){$('prompt').value='';selectExecMode(mode);}return;}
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
  else if(event.type==='bookmark-toggle'){void browserPopovers.openBookmarkPopover();}
  else if(event.type==='open-downloads'){const rect=$('downloads-toggle').getBoundingClientRect();void act('downloads.toggle',{open:true,anchorRight:Math.round(rect.right)});}
  else if(event.type==='zoom'){toast(`页面缩放 ${Math.round((event.factor||1)*100)}%`);}
  else if(event.type==='side-width'){if(!isAiFloat&&Number.isFinite(event.width))sideResizer.applySideWidth(event.width);}
  else if(event.type==='side-resize-end'){
    sideResizer.setDragging(false);
    document.body.classList.remove('ai-resizing');
    if(!isAiFloat&&Number.isFinite(event.width))sideResizer.applySideWidth(event.width,{save:!!event.save});
  }
  else if(event.type==='ask-ai'){
    void (async()=>{
      await refresh();
      if(event.tabId&&state?.active&&event.tabId!==state.active)return;
      if(!$('history').hidden)historySidebar.show(false);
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
await refresh();
sideResizer.syncInitial();
if(state.development){
  const restored=await call('dev.restore');
  if(restored){
    $('prompt').value=typeof restored.draft==='string'?restored.draft:'';
    if(state.settings.models.some(m=>m.id===restored.modelId))modelChoice=restored.modelId;
    render();
  }
  await call('dev.ready');
}
