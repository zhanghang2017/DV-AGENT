import {escapeHTML as escape} from './html.js';
import {icon} from './icons.js';

const MODES=[
  {id:'approval',label:'Approval',icon:'shield',description:'执行网页或工具操作前先请求审批'},
  {id:'full_access',label:'Full access',icon:'shieldAlert',description:'免除常规操作审批；跨站上传文件及关键提交动作仍需最终确认'}
];

export function createApprovalPicker({button,menu,select}){
  const list=menu.querySelector('.approval-options');
  let choice='approval',signature='',open=false;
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
    const options=items(),selected=options.find(item=>item.dataset.approvalOption===choice);
    (edge==='first'?options[0]:edge==='last'?options.at(-1):selected??options[0])?.focus();
  }
  button.onclick=()=>open?close():show();
  button.onkeydown=event=>{
    if(['ArrowDown','ArrowUp'].includes(event.key)){
      event.preventDefault();show(event.key==='ArrowDown'?'first':'last');
    }
  };
  menu.onclick=event=>{
    const option=event.target.closest('[data-approval-option]');
    if(option&&!button.disabled){const next=option.dataset.approvalOption;close();if(next!==choice)Promise.resolve(select(next)).catch(()=>{});}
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
    render(nextChoice='approval'){
      choice=nextChoice==='full_access'?'full_access':'approval';
      const active=MODES.find(mode=>mode.id===choice)??MODES[0];
      button.dataset.mode=active.id;
      button.title=`操作权限 · ${active.label}`;
      button.setAttribute('aria-label',`切换操作权限，当前为 ${active.label}`);
      button.innerHTML=`<span class="approval-icon">${icon(active.icon)}</span><span class="approval-label">${escape(active.label)}</span>${icon('chevronDown')}`;
      if(signature!==choice){
        const focused=menu.contains(document.activeElement)?document.activeElement.dataset.approvalOption:undefined;
        signature=choice;
        list.innerHTML=MODES.map(mode=>`<button type="button" class="approval-option" role="menuitemradio" aria-checked="${mode.id===choice}" tabindex="-1" data-approval-option="${mode.id}" data-mode="${mode.id}"><span class="approval-option-icon">${icon(mode.icon)}</span><span class="approval-option-text"><span class="approval-option-name">${escape(mode.label)}</span><span class="approval-option-desc">${escape(mode.description)}</span></span><span class="approval-option-check">${mode.id===choice?icon('check'):''}</span></button>`).join('');
        if(open&&focused)items().find(item=>item.dataset.approvalOption===focused)?.focus();
      }
      position();
    }
  };
}
