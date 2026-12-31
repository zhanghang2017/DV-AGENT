import {escapeHTML as esc} from './html.js';

export function isAnswerFilled(answer){
  return Boolean(answer&&(answer.selectedIds?.length||answer.customText?.trim()));
}

export function askUserHTML(wizard,highlightIncomplete=false){
  const {id,step,questions,answers}=wizard;
  const q=questions[step],qid=String(q.id||`q_${step+1}`);
  const answer=answers[step]||{selectedIds:[],customText:''};
  const selected=new Set((answer.selectedIds??[]).map(String));
  const options=q.options??[];
  const progress=questions.length>1?`<nav class="interaction-stepper" aria-label="问询进度">${questions.map((item,i)=>`<button type="button" class="interaction-step-dot${i===step?' is-active':''}${isAnswerFilled(answers[i])?' is-done':''}" data-interaction-step="${i}" ${i===step?'aria-current="step"':''} aria-label="第 ${i+1} 题：${esc(item.header||item.question)}">${i+1}</button>`).join('')}<span class="interaction-step-counter">${step+1} / ${questions.length}</span></nav>`:'';
  const optionHTML=options.map(opt=>{
    const scopeTargets=Array.isArray(opt.allowedTargetIds)?opt.allowedTargetIds.filter(x=>typeof x==='string'&&x.trim()):[];
    const scopeHTML=scopeTargets.length?` <span class="interaction-opt-scope">操作范围：${esc(scopeTargets.join('、'))}</span>`:'';
    const fullText=[opt.label,opt.description,scopeTargets.length?`操作范围：${scopeTargets.join('、')}`:''].filter(Boolean).join('\n');
    return `<label class="interaction-opt" title="${esc(fullText)}"><input type="${q.multiSelect?'checkbox':'radio'}" name="ask-user-${esc(qid)}" value="${esc(opt.id)}"${selected.has(String(opt.id))?' checked':''}><span class="interaction-opt-copy"><span class="interaction-opt-label">${esc(opt.label)}</span>${opt.description?` <span class="interaction-opt-desc">${esc(opt.description)}</span>`:''}${scopeHTML}</span></label>`;
  }).join('');
  const custom=q.allowCustom!==false?`<label class="interaction-custom-field"><span>${options.length?'补充回答（可选）':'你的回答'}</span><textarea class="interaction-custom" maxlength="500" rows="1" placeholder="${options.length?'也可以填写自己的回答':'请输入你的回答'}">${esc(answer.customText||'')}</textarea></label>`:'';
  return `<div class="interaction-head"><strong>需要你的回答</strong>${progress}</div><div class="interaction-body"><section class="interaction-question-block${highlightIncomplete?' is-incomplete':''}" data-question-id="${esc(qid)}" aria-labelledby="ask-user-question">${q.header?`<div class="interaction-q-header">${esc(q.header)}</div>`:''}<h3 id="ask-user-question" class="interaction-question" tabindex="-1">${esc(q.question)}</h3>${options.length?`<div class="interaction-options" role="${q.multiSelect?'group':'radiogroup'}" aria-labelledby="ask-user-question">${optionHTML}</div>`:''}${custom}${highlightIncomplete?'<div class="interaction-hint" role="alert">请先选择一项或填写回答。</div>':''}</section></div><div class="interaction-error" role="alert" hidden></div><div class="interaction-actions"><div class="interaction-secondary"><button type="button" data-interaction-stop="${esc(id)}">取消任务</button><button type="button" data-interaction-skip="${esc(id)}">跳过问询</button></div><div class="interaction-navigation">${step>0?`<button type="button" data-interaction-prev="${esc(id)}">上一题</button>`:''}${step<questions.length-1?`<button type="button" class="primary" data-interaction-next="${esc(id)}">下一题</button>`:`<button type="button" class="primary" data-interaction-submit="${esc(id)}">提交回答</button>`}</div></div>`;
}

export function saveAnswer(card,wizard){
  if(!card||!wizard)return;
  const block=card.querySelector('.interaction-question-block');
  const answer=wizard?.answers[wizard.step];
  if(!block||!answer)return;
  answer.selectedIds=[...block.querySelectorAll('input:checked')].map(input=>input.value);
  answer.customText=block.querySelector('.interaction-custom')?.value??'';
}

export function createDrafts(){
  const drafts=new Map();
  const key=(profile,run)=>JSON.stringify([profile,run.chatId,run.runId,run.pendingInteraction.id]);
  return {
    prune(profile,runs){
      const live=new Set(runs.filter(r=>r.status==='waiting_user'&&r.pendingInteraction).map(r=>key(profile,r)));
      for(const id of drafts.keys())if(!live.has(id))drafts.delete(id);
    },
    get(profile,run,questions){
      const id=key(profile,run);
      if(!drafts.has(id))drafts.set(id,{
        id:run.pendingInteraction.id,step:0,questions,
        answers:questions.map((q,i)=>({questionId:String(q.id||`q_${i+1}`),selectedIds:[],customText:''}))
      });
      return drafts.get(id);
    }
  };
}

export function updateSubmission(card,draft){
  for(const control of card.querySelectorAll('button,input,textarea'))control.disabled=!!(draft.sending||draft.accepted);
  const error=card.querySelector('.interaction-error');
  if(error){
    error.hidden=!draft.error&&!draft.accepted;
    error.textContent=draft.accepted?'回答已提交，等待同步。':draft.error||'';
    if(draft.accepted){
      const button=card.ownerDocument.createElement('button');
      button.textContent='刷新状态';
      button.dataset.interactionRefresh='true';
      error.append(button);
    }
  }
}
export async function submitAnswer(card,send,draft){
  if(draft.sending||draft.accepted)return;
  const node=card.querySelector('.interaction-question-block');
  draft.sending=true;
  draft.error='';
  updateSubmission(card,draft);
  try{await send();draft.accepted=true;}
  catch(cause){draft.error='提交失败，请重试。 '+(cause?.message||'');}
  finally{
    draft.sending=false;
    if(node===card.querySelector('.interaction-question-block'))updateSubmission(card,draft);
  }
  return draft.accepted;
}
