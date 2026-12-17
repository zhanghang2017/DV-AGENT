import {escapeHTML as escape} from './html.js';
import {icon} from './icons.js';


export function createModelPicker({button,menu,select,configure}){
  const list=menu.querySelector('.model-options'),settings=menu.querySelector('#chat-settings');
  let models=[],choice='',signature='',open=false;
  const items=()=>[...menu.querySelectorAll('[role^="menuitem"]')];
  function position(){
    if(!open)return;
    const anchor=button.getBoundingClientRect(),panel=button.closest('.ai-panel').getBoundingClientRect();
    const width=Math.min(280,panel.width-28,window.innerWidth-28);
    menu.style.width=`${width}px`;
    menu.style.left=`${Math.max(panel.left+14,Math.min(anchor.right-width,panel.right-width-14))}px`;
    menu.style.bottom=`${window.innerHeight-anchor.top+8}px`;
    menu.style.maxHeight=`${Math.max(100,Math.min(380,anchor.top-panel.top-16))}px`;
  }
  function close(restoreFocus=true){
    if(!open)return;
    open=false;menu.hidden=true;button.setAttribute('aria-expanded','false');
    if(restoreFocus&&!button.disabled)button.focus();
  }
  function show(edge){
    if(button.disabled)return;
    if(!models.length){configure();return;}
    open=true;menu.hidden=false;button.setAttribute('aria-expanded','true');position();
    const options=items(),selected=options.find(item=>item.dataset.modelOption===choice);
    (edge==='first'?options[0]:edge==='last'?options.at(-1):selected??options[0])?.focus();
  }
  button.onclick=()=>open?close():show();
  button.onkeydown=event=>{
    if(['ArrowDown','ArrowUp'].includes(event.key)){
      event.preventDefault();show(event.key==='ArrowDown'?'first':'last');
    }
  };
  menu.onclick=event=>{
    const option=event.target.closest('[data-model-option]');
    if(option&&!button.disabled){select(option.dataset.modelOption);close();}
  };
  settings.onclick=()=>{close();configure();};
  menu.onkeydown=event=>{
    if(event.key==='Escape'){event.preventDefault();event.stopPropagation();close();return;}
    if(['ArrowDown','ArrowUp','Home','End'].includes(event.key)){
      event.preventDefault();const options=items(),index=options.indexOf(document.activeElement);
      options[event.key==='Home'?0:event.key==='End'?options.length-1:(index+(event.key==='ArrowDown'?1:-1)+options.length)%options.length]?.focus();
    }else if(event.key==='Enter'||event.key===' '){event.preventDefault();document.activeElement?.click();}
    else if(event.key==='Tab'){close();}
  };
  document.addEventListener('pointerdown',event=>{if(open&&!menu.contains(event.target)&&!button.contains(event.target))close(false);});
  document.addEventListener('focusin',event=>{if(open&&!menu.contains(event.target)&&!button.contains(event.target))close(false);});
  window.addEventListener('resize',position);
  return {
    close,
    render(nextModels,nextChoice,disabled){
      models=nextModels;choice=nextChoice;
      button.disabled=disabled;
      const model=models.find(value=>value.id===choice);
      button.dataset.modelId=model?.id??'';
      const title=model?`${model.name} · ${model.model}${model.hasKey?'':'（未配置密钥）'}`:'配置模型';
      button.title=title;button.setAttribute('aria-label',model?`切换模型，当前为 ${model.name}`:title);
      const name=model?.name??'配置模型';
      if(button.querySelector('.model-label')?.textContent!==name){button.innerHTML=`<span class="model-label">${escape(name)}</span>${icon('chevronDown')}`;}
      const nextSignature=JSON.stringify([models.map(({id,name,model,hasKey})=>[id,name,model,!!hasKey]),choice]);
      if(signature!==nextSignature){
        const focused=menu.contains(document.activeElement)?document.activeElement.dataset.modelOption:undefined;
        signature=nextSignature;
        list.innerHTML=models.map(value=>`<button type="button" class="model-option" role="menuitemradio" aria-checked="${value.id===choice}" tabindex="-1" data-model-option="${escape(value.id)}" title="${escape(value.name)} · ${escape(value.model)}${value.hasKey?'':'（未配置密钥）'}"><span class="model-option-text"><span class="model-option-name">${escape(value.name)}</span><span class="model-option-id">${escape(value.model)}${value.hasKey?'':' · 未配置密钥'}</span></span><span class="model-option-check">${value.id===choice?icon('check'):''}</span></button>`).join('');
        if(open&&focused)items().find(item=>item.dataset.modelOption===(models.some(value=>value.id===focused)?focused:choice))?.focus();
      }
      if(disabled||!models.length)close(false);
      position();
    }
  };
}
