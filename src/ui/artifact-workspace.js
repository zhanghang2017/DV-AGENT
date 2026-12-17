import {bindDropdown} from './dropdown.js';

export function createArtifactWorkspace(panel,{request,renderMarkdown}){
  const section=document.createElement('section');
  section.className='artifact-workspace';
  section.hidden=true;
  section.setAttribute('aria-label','产物工作区');
  section.innerHTML=`
    <header><strong class="artifact-workspace-name"></strong><button type="button" class="artifact-workspace-return">返回对话</button></header>
    <div class="artifact-workspace-status" role="status"></div>
    <div class="artifact-workspace-panes">
      <article class="artifact-workspace-preview markdown" aria-label="内容预览"></article>
      <textarea readonly aria-label="选择要修改的原文" class="artifact-workspace-source" spellcheck="false"></textarea>
    </div>
    <label class="artifact-workspace-instruction">修改选区<textarea rows="2" maxlength="2000" placeholder="说明要怎么改"></textarea></label>
    <div class="artifact-workspace-actions">
      <button type="button" class="primary" data-action="suggest">生成建议</button>
      <button type="button" data-action="open">刷新版本</button>
      <button type="button" data-action="export">保存当前版本副本</button>
    </div>
    <div class="artifact-workspace-versions"></div>
    <div class="artifact-workspace-diff" hidden>
      <div><strong>修改前</strong><pre class="artifact-workspace-before"></pre></div>
      <div><strong>修改后</strong><pre class="artifact-workspace-after"></pre></div>
      <div class="artifact-workspace-actions"><button type="button" data-action="discard">取消建议</button><button type="button" data-action="commit" class="primary">确认提交</button></div>
    </div>`;
  panel.append(section);
  const query=selector=>section.querySelector(selector);
  const source=query('.artifact-workspace-source');
  const instruction=query('.artifact-workspace-instruction textarea');
  const status=query('.artifact-workspace-status');
  const diff=query('.artifact-workspace-diff');
  const versions=query('.artifact-workspace-versions');
  let target=null,current=null,proposal=null;
  let focusOrigin=null,versionControls=null;
  let busy=false;

  function close(){
    target=null;current=null;proposal=null;busy=false;
    versionControls?.abort();
    section.hidden=true;panel.classList.remove('artifact-workspace-open');
    if(focusOrigin?.isConnected)focusOrigin.focus();
    focusOrigin=null;
  }
  query('.artifact-workspace-return').addEventListener('click',close);
  section.addEventListener('keydown',event=>{
    if(event.key==='Escape'&&versions.querySelector('[aria-expanded="true"]')===null){
      event.preventDefault();close();
    }
  });

  function showVersionMenu(){
    versionControls?.abort();
    versions.replaceChildren();
    const previous=current.versions.filter(version=>version.id!==current.id);
    if(!previous.length)return;
    const picker=document.createElement('div');
    picker.className='ui-picker';
    picker.innerHTML='<button type="button" class="ui-picker-trigger" aria-haspopup="menu" aria-expanded="false"><span class="source-label">历史版本</span></button><div class="ui-picker-menu" role="menu" hidden></div>';
    const menu=picker.lastElementChild;
    for(const version of previous){
      const button=document.createElement('button');
      button.className='ui-picker-option';button.type='button';button.tabIndex=-1;
      button.setAttribute('role','menuitemradio');
      button.setAttribute('aria-checked','false');
      button.dataset.value=version.id;
      const label=document.createElement('span'),check=document.createElement('span');
      label.className='source-label';check.className='source-check';
      label.textContent=`版本 ${version.position} · ${new Date(version.createdAt).toLocaleString()}`;
      button.append(label,check);
      menu.append(button);
    }
    versions.append(picker);
    versionControls=new AbortController();
    bindDropdown(picker.firstElementChild,menu,option=>void perform('restore',{restoreId:option.dataset.value}),{signal:versionControls.signal});
  }
  function showCurrent(value){
    current=value;proposal=null;diff.hidden=true;
    source.value=value.text;
    const preview=query('.artifact-workspace-preview');
    if(/\.txt$/i.test(target.name)){
      const pre=document.createElement('pre');
      pre.textContent=value.text;preview.replaceChildren(pre);
    }else preview.innerHTML=renderMarkdown(value.text);
    status.textContent=`版本 ${value.versions[0].position}`;
    showVersionMenu();
  }
  async function perform(action,fields={}){
    if(!target||busy)return;
    const active=target;
    busy=true;
    const buttons=[...section.querySelectorAll('button:not(.artifact-workspace-return)')];
    buttons.forEach(button=>{button.disabled=true;});
    try{
      const value=await request('artifact.revision',{...active,action,version:current?.id,proposalId:proposal?.id,...fields});
      if(target!==active)return;
      if(action==='export'){if(value)status.textContent='已保存版本 '+current.versions[0].position;}
      else if(action==='open'||action==='commit')showCurrent(value);
      else if(action==='discard'){proposal=null;diff.hidden=true;}
      else{
        proposal=value;
        query('.artifact-workspace-before').textContent=value.before;
        query('.artifact-workspace-after').textContent=value.after;
        diff.hidden=false;
      }
    }catch(error){
      if(target===active)status.textContent=error.message.replace(/^Error invoking remote method '[^']+': Error: /,'');
    }finally{
      if(target===active){
        busy=false;buttons.forEach(button=>{button.disabled=false;});
        if(proposal&&(action==='suggest'||action==='restore'))query('[data-action="commit"]').focus();
      }
    }
  }
  section.addEventListener('click',event=>{
    const action=event.target.closest('button[data-action]')?.dataset.action;
    if(action==='suggest'){
      void perform(action,{start:source.selectionStart,end:source.selectionEnd,instruction:instruction.value});
    }else if(action)void perform(action);
  });
  return {
    close,
    open(chatId,name,button){
      close();focusOrigin=button;target={chatId,name};
      query('.artifact-workspace-name').textContent=name.split('/').pop();
      query('.artifact-workspace-preview').replaceChildren();source.value='';instruction.value='';
      versions.replaceChildren();diff.hidden=true;
      status.textContent='正在打开版本…';
      section.hidden=false;panel.classList.add('artifact-workspace-open');
      query('.artifact-workspace-return').focus();
      void perform('open');
    },
    sync(chatId){if(target&&target.chatId!==chatId)close();},
  };
}
