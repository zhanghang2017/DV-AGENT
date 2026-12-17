import {patchWorkerPanel} from './task-panels.js';

export function formatWorkTime(milliseconds=0){
  const seconds=Math.floor(Math.max(0,milliseconds)/1000);
  return `${seconds>=60?`${Math.floor(seconds/60)}m `:''}${seconds%60}s`;
}

function formatBytes(bytes=0){
  const n=Math.max(0,Number(bytes)||0);
  if(n<1024)return `${n} B`;
  if(n<1024*1024)return `${(n/1024).toFixed(1)} KB`;
  return `${(n/(1024*1024)).toFixed(1)} MB`;
}

function previewableArtifact(name=''){
  const ext=String(name).split('.').pop()?.toLowerCase()??'';
  return ['html','htm','svg','pdf','png','jpg','jpeg','webp','txt','md','json','csv','tsv'].includes(ext);
}
function artifactPreviewUrl(item){
  const ext=String(item?.name||'').split('.').pop()?.toLowerCase()??'';
  const url=item?.previewUrl||'';
  if(!url)return '';
  return ['csv','tsv','md'].includes(ext)&&!url.includes('?')?`${url}?preview=1`:url;
}

function isInternalArtifactPath(name=''){
  const parts=String(name||'').replace(/\\/g,'/').replace(/^\/+/,'').split('/').filter(Boolean);
  return parts.some(p=>p.startsWith('.')||p==='__pycache__'||p==='node_modules');
}

function renderArtifactCards(container,artifacts,chatId,delivery){
  const list=(Array.isArray(artifacts)?artifacts:[]).filter(item=>{
    if(!item)return false;
    const published=/^\.deliveries\/[a-f0-9]{24}\/(.+)$/.exec(item.name??'');
    if(published&&/^[a-f0-9]{64}$/.test(item.digest??'')&&published[1]===item.sourceName){
      return !isInternalArtifactPath(item.sourceName);
    }
    return !isInternalArtifactPath(item.name);
  });
  const missing=delivery?.missing??[];
  container.hidden=!list.length&&!missing.length;
  if(container.hidden){container.dataset.sig='';reconcile(container,[]);return;}
  const signature=JSON.stringify([missing,list.map(a=>[a.name,a.sizeBytes,a.updatedAt,chatId||''])]);
  if(container.dataset.sig===signature)return;
  container.dataset.sig=signature;
  const nodes=list.map(item=>{
    const row=document.createElement('div');
    row.className='artifact-link-row';
    row.dataset.artifactName=item.name||'';
    const link=document.createElement('button');
    link.type='button';
    link.className='artifact-link';
    link.textContent=item.displayName||item.name||'未命名产物';
    const sizeText=item.sizeBytes?` (${formatBytes(item.sizeBytes)})`:'';
    link.title=`${item.path||item.name||''}${sizeText}`;
    if(item.previewUrl&&previewableArtifact(item.name)){
      link.dataset.artifactPreview=artifactPreviewUrl(item);
    }else{
      link.dataset.artifactOpen=item.name||'';
      if(chatId)link.dataset.artifactChat=chatId;
    }
    const actions=document.createElement('span');
    actions.className='artifact-link-actions';
    if(item.name){
      const revealBtn=document.createElement('button');
      revealBtn.type='button';
      revealBtn.className='artifact-link-action';
      revealBtn.textContent='文件夹';
      revealBtn.dataset.artifactReveal=item.name;
      if(chatId)revealBtn.dataset.artifactChat=chatId;
      const save=document.createElement('button');
      save.type='button';
      save.className='artifact-link-action';
      save.textContent=/\.(md|txt)$/i.test(item.name)?'保存原始副本':'保存副本';
      save.dataset.artifactSave=item.name;
      if(chatId)save.dataset.artifactChat=chatId;
      actions.append(revealBtn,save);
      if(chatId&&/\.(md|txt)$/i.test(item.name)){
        const revise=document.createElement('button');
        revise.type='button';
        revise.className='artifact-link-action';
        revise.textContent=/\.txt$/i.test(item.name)?'编辑文本':'编辑 Markdown';
        revise.dataset.artifactRevise=item.name;
        revise.dataset.artifactChat=chatId;
        actions.prepend(revise);
      }
    }
    row.append(link,actions);
    return row;
  });
  if(missing.length){
    const status=document.createElement('div');
    status.className='turn-delivery-status';
    for(const requirement of missing){
      const item=document.createElement('div');
      item.textContent=`未交付 · ${requirement}`;
      status.append(item);
    }
    nodes.unshift(status);
  }
  reconcile(container,nodes);
}

function reconcile(parent,children){
  let next=parent.firstChild;
  for(const child of children){
    if(child!==next)parent.insertBefore(child,next);
    next=child.nextSibling;
  }
  while(next){const obsolete=next;next=next.nextSibling;obsolete.remove();}
}

function patchTurnWorkers(turn,workers){
  if(workers?.some(worker=>worker.status==='queued'||worker.status==='running')){
    if(!turn.workers){
      turn.workers=document.createElement('section');
      turn.workers.className='worker-panel';
      turn.workers.setAttribute('aria-label','子任务');
      turn.node.insertBefore(turn.workers,turn.answer);
    }
    patchWorkerPanel(turn.workers,workers);
  }else if(turn.workers){
    turn.workers.remove();
    turn.workers=null;
  }
}

function patchTurnActivity(turn,items){
  if(!items.length){
    turn.activity?.remove();
    turn.activity=null;
    return;
  }
  if(!turn.activity){
    turn.activity=document.createElement('ul');
    turn.activity.className='turn-activity';
    turn.activity.setAttribute('aria-label','最近活动');
    turn.node.insertBefore(turn.activity,turn.details.nextSibling);
  }
  const rows=new Map(Array.from(turn.activity.children,row=>[row.dataset.activityId,row]));
  reconcile(turn.activity,items.map(item=>{
    const row=rows.get(item.id)??document.createElement('li');
    row.dataset.activityId=item.id;
    row.dataset.status=item.status;
    if(row.textContent!==item.text)row.textContent=item.text;
    return row;
  }));
}

// Detailed work starts collapsed, with live status in its summary.
export function createTurnView(root){
  const turns=new Map();
  let active=null;
  function setDetailsOpen(turn,open){
    if(turn.details.open===open)return;
    turn.expectedOpen=open;
    turn.details.open=open;
  }
  function label(turn,timing){
    const live=active?.runId===turn.id;
    const status=live?active.status:turn.run?.status;
    const elapsed=formatWorkTime(timing?.elapsedMs??turn.run?.timing?.elapsedMs??0);
    const toolCount=turn.toolCount??0;
    const toolText=toolCount>0?` · ${toolCount} 次工具`:'';
    const suffix=!live&&status==='failed'&&turn.run?.deliverySummary?.published>0&&turn.run?.deliverySummary?.missing?.length?'部分完成':
      {waiting_permission:'等待授权',waiting_user:'等待确认',cancelled:'已停止',failed:'失败',interrupted:'已中断'}[status];
    if(live){
      const head=turn.phaseText||suffix||'等待模型响应';
      turn.label.textContent=`${head} · 本轮 ${elapsed}${toolText}`;
    }else{
      turn.label.textContent=`Worked for ${elapsed}${toolText}${suffix?` · ${suffix}`:''}`;
    }
  }
  return {
    reset(){turns.clear();active=null;},
    render(messages,entries,runs,run,recentActivity=[]){
      active=run;
      const metadata=new Map(runs.map(value=>[value.runId,value]));
      if(run)metadata.set(run.runId,run);
      const groups=new Map(),order=[];
      for(const message of messages){
        const entry=entries.get(message._position);
        if(message.role==='user'){
          if(entry)order.push(entry.node);
          if(run&&message.runId===run.runId&&!groups.has(run.runId)){
            groups.set(message.runId,[]);
            order.push(message.runId);
          }
        }else if(message.role==='assistant'&&entry){
          if(!message.runId){order.push(entry.node);continue;}
          if(!groups.has(message.runId)){groups.set(message.runId,[]);order.push(message.runId);}
          groups.get(message.runId).push(entry);
        }
      }
      if(run&&!groups.has(run.runId)){groups.set(run.runId,[]);order.push(run.runId);}
      for(const [id,items] of groups){
        let turn=turns.get(id);
        if(!turn){
          const node=document.createElement('section');node.className='assistant-turn';node.dataset.runId=id;
          const details=document.createElement('details');details.className='work-step';
          const summary=document.createElement('summary'),text=document.createElement('span');summary.append(text);
          const expandLabel=document.createElement('span');expandLabel.className='work-expand-label';expandLabel.textContent='完整过程';
          summary.append(expandLabel);
          const process=document.createElement('div');process.className='work-content';details.append(summary,process);
          const answer=document.createElement('div');answer.className='turn-answer message assistant';
          const indicator=document.createElement('div');indicator.className='turn-stream-indicator';indicator.hidden=true;
          indicator.setAttribute('aria-hidden','true');
          indicator.append(document.createElement('span'),document.createElement('span'),document.createElement('span'));
          const artifactsEl=document.createElement('div');artifactsEl.className='turn-artifacts';artifactsEl.hidden=true;
          node.append(details,answer,indicator,artifactsEl);
          turn={id,node,details,label:text,expandLabel,process,answer,indicator,artifacts:artifactsEl,phaseText:'',lastTiming:null,toolCount:0,userToggled:false,expectedOpen:undefined};
          details.addEventListener('toggle',()=>{
            if(turn.expectedOpen!==undefined&&details.open===turn.expectedOpen){
              turn.expectedOpen=undefined;
              return;
            }
            turn.expectedOpen=undefined;
            turn.userToggled=true;
          });
          turns.set(id,turn);
        }
        turn.run=metadata.get(id);
        const live=run?.runId===id;
        if(!live)turn.indicator.hidden=true;
        patchTurnWorkers(turn,live?run.workers:null);
        patchTurnActivity(turn,live?recentActivity:[]);
        const last=items.at(-1),latest=messages.filter(m=>m.runId===id).at(-1);
        const final=live
          ?(latest===last?.message&&!last?.message.tool_calls?.length&&last?.message.content?last:null)
          :items.find(entry=>entry.message._position===turn.run?.answerMessageIndex)
            ??[...items].reverse().find(entry=>entry.message.content&&!entry.message.tool_calls?.length);
        // Restore a former answer before moving the new answer outside the process.
        for(const entry of items){
          if(entry!==final&&entry.body.parentNode!==entry.node)entry.process.restoreBody();
          entry.node.hidden=entry===final&&!entry.message.reasoning&&!entry.message.tool_calls?.length;
        }
        const hasProcess=items.some(entry=>entry!==final||!!entry.message.reasoning||!!entry.message.tool_calls?.length);
        turn.expandLabel.hidden=!hasProcess;
        turn.toolCount=items.reduce((sum,entry)=>sum+(entry.message.tool_calls?.length??0),0);
        turn.details.hidden=!live&&!hasProcess;
        turn.details.dataset.live=String(live);
        turn.details.dataset.status=live?(run?.status==='waiting_permission'||run?.status==='waiting_user'?run.status:'running'):(turn.run?.status??'completed');
        if(!turn.userToggled)setDetailsOpen(turn,false);
        reconcile(turn.process,items.map(entry=>entry.node));
        reconcile(turn.answer,final?[final.body]:[]);
        turn.answer.hidden=!final;
        renderArtifactCards(
          turn.artifacts,live?run.artifacts:turn.run?.artifacts,turn.run?.chatId??run?.chatId,turn.run?.deliverySummary,
        );
        turn.lastTiming=live?run.timing:null;
        label(turn,turn.lastTiming);
      }
      reconcile(root,order.map(item=>typeof item==='string'?turns.get(item).node:item));
      for(const id of turns.keys())if(!groups.has(id))turns.delete(id);
    },
    tick(timing){if(timing){const turn=turns.get(timing.runId);if(turn){
      turn.lastTiming=timing;
      label(turn,timing);
      for(const node of turn.process.querySelectorAll('.reasoning-step[data-status="thinking"]'))node.firstElementChild.firstElementChild.textContent=`Thinking for ${formatWorkTime(Number(node.dataset.elapsedMs)+Math.max(0,performance.now()-Number(node.dataset.sampledAt)))}`;
    }}} ,
    phase(text,{streamingAnswer=false}={}){
      const turn=turns.get(active?.runId);
      if(!turn)return;
      turn.phaseText=text||'';
      turn.label.title=text||'';
      turn.indicator.hidden=!streamingAnswer;
      label(turn,turn.lastTiming);
    }
  };
}
