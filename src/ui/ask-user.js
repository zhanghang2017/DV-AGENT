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
  const optionHTML=options.map(opt=>`<label class="interaction-opt"><input type="${q.multiSelect?'checkbox':'radio'}" name="ask-user-${esc(qid)}" value="${esc(opt.id)}"${selected.has(String(opt.id))?' checked':''}><span class="interaction-opt-copy"><span class="interaction-opt-label">${esc(opt.label)}</span>${opt.description?`<span class="interaction-opt-desc">${esc(opt.description)}</span>`:''}</span></label>`).join('');
  const custom=q.allowCustom!==false?`<label class="interaction-custom-field"><span>${options.length?'补充回答（可选）':'你的回答'}</span><textarea class="interaction-custom" maxlength="500" rows="2" placeholder="${options.length?'也可以填写自己的回答':'请输入你的回答'}">${esc(answer.customText||'')}</textarea></label>`:'';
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

export async function submitAnswer(card,send){
  if(card.dataset.submitting==='true')return;
  card.dataset.submitting='true';
  const controls=[...card.querySelectorAll('button,input,textarea')];
  const disabled=controls.map(control=>control.disabled);
  const error=card.querySelector('.interaction-error');
  if(error)error.hidden=true;
  controls.forEach(control=>control.disabled=true);
  try{await send();}
  catch(cause){
    if(error){error.textContent=`提交失败，请重试。${cause?.message?` ${cause.message}`:''}`;error.hidden=false;}
  }finally{
    controls.forEach((control,i)=>control.disabled=disabled[i]);
    delete card.dataset.submitting;
  }
}
