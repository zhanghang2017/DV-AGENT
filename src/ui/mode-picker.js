import {escapeHTML as escape} from './html.js';
import {icon} from './icons.js';

const MODES=[
  {id:'craft',label:'Craft',icon:'sparkle',description:'自主拆解任务并端到端执行交付'},
  {id:'plan',label:'Plan',icon:'layers',description:'先生成执行计划，确认后再开始操作'},
  {id:'ask',label:'Ask',icon:'search',description:'仅使用只读工具探查并直接回答'}
];

export function createModePicker({button,menu,select}){
  const list=menu.querySelector('.mode-options');
  let choice='craft',signature='',open=false;
  const items=()=>[...menu.querySelectorAll('[role^="menuitem"]')];
  function position(){
    if(!open)return;
    const anchor=button.getBoundingClientRect(),panel=button.closest('.ai-panel').getBoundingClientRect();
    const width=Math.min(300,panel.width-28,window.innerWidth-28);
    menu.style.width=`${width}px`;
    menu.style.left=`${Math.max(panel.left+14,Math.min(anchor.left,panel.right-width-14))}px`;
    menu.style.bottom=`${window.innerHeight-anchor.top+8}px`;
    menu.style.maxHeight=`${Math.max(100,Math.min(280,anchor.top-panel.top-16))}px`;
  }
  function close(restoreFocus=true){
    if(!open)return;
    open=false;menu.hidden=true;button.setAttribute('aria-expanded','false');
    if(restoreFocus&&!button.disabled)button.focus();
  }
  function show(edge){
    if(button.disabled)return;
    open=true;menu.hidden=false;button.setAttribute('aria-expanded','true');position();
    const options=items(),selected=options.find(item=>item.dataset.modeOption===choice);
    (edge==='first'?options[0]:edge==='last'?options.at(-1):selected??options[0])?.focus();
  }
  button.onclick=()=>open?close():show();
  button.onkeydown=event=>{
    if(['ArrowDown','ArrowUp'].includes(event.key)){
      event.preventDefault();show(event.key==='ArrowDown'?'first':'last');
    }
  };
  menu.onclick=event=>{
    const option=event.target.closest('[data-mode-option]');
    if(option&&!button.disabled){const next=option.dataset.modeOption;close();if(next!==choice)Promise.resolve(select(next)).catch(()=>{});}
  };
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
    render(nextChoice='craft'){
      choice=MODES.some(m=>m.id===nextChoice)?nextChoice:'craft';
      const active=MODES.find(mode=>mode.id===choice)??MODES[0];
      button.dataset.execMode=active.id;
      button.title=`执行模式 · ${active.label}`;
      button.setAttribute('aria-label',`切换执行模式，当前为 ${active.label}`);
      button.innerHTML=`<span class="approval-icon">${icon(active.icon)}</span><span class="approval-label">${escape(active.label)}</span>${icon('chevronDown')}`;
      if(signature!==choice){
        const focused=menu.contains(document.activeElement)?document.activeElement.dataset.modeOption:undefined;
        signature=choice;
        list.innerHTML=MODES.map(mode=>`<button type="button" class="approval-option" role="menuitemradio" aria-checked="${mode.id===choice}" tabindex="-1" data-mode-option="${mode.id}" data-exec-mode="${mode.id}"><span class="approval-option-icon">${icon(mode.icon)}</span><span class="approval-option-text"><span class="approval-option-name">${escape(mode.label)}</span><span class="approval-option-desc">${escape(mode.description)}</span></span><span class="approval-option-check">${mode.id===choice?icon('check'):''}</span></button>`).join('');
        if(open&&focused)items().find(item=>item.dataset.modeOption===focused)?.focus();
      }
      position();
    }
  };
}
