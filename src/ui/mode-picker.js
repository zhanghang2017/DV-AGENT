import {escapeHTML as escape} from './html.js';
import {icon} from './icons.js';

export const EXEC_MODES=[
  {id:'ask',label:'Ask',icon:'search',description:'只读探查并回答'},
  {id:'plan',label:'Plan',icon:'layers',description:'先规划，确认后执行'},
  {id:'craft',label:'Craft',icon:'sparkle',description:'自主执行并交付'},
];

export const normalizeExecMode=value=>EXEC_MODES.some(mode=>mode.id===value)?value:'craft';
export const modeCommand=text=>EXEC_MODES.find(mode=>`/${mode.id}`===text.trim().toLowerCase())?.id;

export function createModeIndicator({button,open}){
  button.onclick=()=>{if(!button.disabled)open();};
  return {
    render(value='craft',disabled=false){
      const mode=EXEC_MODES.find(item=>item.id===normalizeExecMode(value));
      button.hidden=mode.id==='craft';
      button.disabled=disabled;
      button.dataset.execMode=mode.id;
      button.title=`当前模式 · ${mode.label} · 使用 / 切换`;
      button.setAttribute('aria-label',`当前模式 ${mode.label}，打开 Mode 快捷菜单`);
      button.innerHTML=`<span class="approval-icon">${icon(mode.icon)}</span><span class="approval-label">${escape(mode.label)}</span>`;
    },
  };
}
