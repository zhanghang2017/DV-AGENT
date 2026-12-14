import {createSkillPicker,matchingSkills} from './skill-picker.js';
import {EXEC_MODES} from './mode-picker.js';

export function matchingSlashItems(settings,query,{mode='craft',busy=false,contextPercent=0}={}){
  const skills=matchingSkills(settings,query==='技能'||query==='skills'?'':query)
    .map(item=>({...item,icon:'skill',kind:'skill',category:'技能'}));
  const commands=[{id:'compact',kind:'command',icon:'compact',name:'Compact',command:'/compact',
    description:`压缩对话上下文（已用 ${contextPercent}%）`,source:'指令',category:'指令',disabled:busy}];
  const modes=EXEC_MODES.map(item=>({...item,kind:'mode',name:item.label,command:`/${item.id}`,
    source:'Mode',category:'Mode',current:item.id===mode,disabled:busy}));
  const matches=item=>[item.name,item.command,item.description,item.category].some(value=>value?.toLowerCase().includes(query));
  if(query==='mode')return modes;
  if(query==='指令'||query==='commands')return commands;
  if(commands.some(item=>item.command===`/${query}`))return commands.filter(item=>item.command===`/${query}`);
  if(modes.some(item=>item.command===`/${query}`))return modes.filter(item=>item.command===`/${query}`);
  return [...skills,...commands.filter(matches),...modes.filter(matches)];
}

export function createSlashPicker({getState,...options}){
  return createSkillPicker({...options,getOptions:(settings,query)=>matchingSlashItems(settings,query,getState())});
}
