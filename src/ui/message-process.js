import {formatWorkTime} from './turn-view.js';
import {traceTiming} from './execution-view.js';

export function mergeLinkedTraces(previous=[],latest=[]){
  return [...new Map([...previous,...latest].map(trace=>[trace.id,trace])).values()];
}

export function renderToolTrace(node,trace){
  if(!node.firstElementChild){
    node.className='trace tool-step';
    node.innerHTML='<summary><b></b><span></span></summary><pre></pre><button type="button" hidden>查看页面</button>';
  }
  node.dataset.callId=trace.id;
  node.dataset.status=trace.invocationStatus??trace.status;
  const header=node.firstElementChild,detail=node.querySelector('pre'),view=node.lastElementChild;
  view.hidden=!trace.openedTabId;
  view.dataset.agentViewTab=trace.openedTabId??'';
  const status=traceTiming(trace);
  const result=`调用 ID：${trace.id}\n${trace.startedAt?'开始：'+new Date(trace.startedAt).toLocaleString()+'\n':''}${trace.arguments?'参数：'+JSON.stringify(trace.arguments,null,2)+'\n':''}${trace.detail||trace.target||''}`;
  if(header.firstElementChild.textContent!==trace.name)header.firstElementChild.textContent=trace.name;
  if(header.lastElementChild.textContent!==status)header.lastElementChild.textContent=status;
  if(detail.textContent!==result)detail.textContent=result;
}

export function createMessageProcess(node,body){
  const reasoning=document.createElement('details');reasoning.className='reasoning-step';reasoning.hidden=true;
  reasoning.innerHTML='<summary><span></span></summary><div class="reasoning-content"></div>';
  const tools=document.createElement('div');tools.className='message-tools';tools.hidden=true;
  node.replaceChildren(reasoning,body,tools);
  const toolNodes=new Map();
  return {
    restoreBody(){node.insertBefore(body,tools);},
    render(message,traces,{thinking=false,pending=false,results=new Map()}={}){
      reasoning.hidden=!message.reasoning;
      if(message.reasoning){
        const status=thinking?'thinking':message.reasoningStatus==='thinking'?'interrupted':message.reasoningStatus??'completed';
        reasoning.dataset.status=status;
        const label=`Thinking for ${formatWorkTime(message.reasoningElapsedMs??0)}`;
        const elapsed=message.reasoningElapsedMs??0;
        if(Number(reasoning.dataset.elapsedMs)!==elapsed||!reasoning.dataset.sampledAt){reasoning.dataset.elapsedMs=elapsed;reasoning.dataset.sampledAt=performance.now();}
        reasoning.firstElementChild.firstElementChild.textContent=label;
        if(reasoning.lastElementChild.textContent!==message.reasoning)reasoning.lastElementChild.textContent=message.reasoning;
      }
      body.hidden=!message.content;
      const calls=message.tool_calls??[],ids=new Set(calls.map(call=>call.id));
      tools.hidden=!calls.length;
      for(const [id,child] of toolNodes)if(!ids.has(id)){child.remove();toolNodes.delete(id);}
      let next=tools.firstElementChild;
      for(const call of calls){
        let child=toolNodes.get(call.id);
        if(!child){child=document.createElement('details');toolNodes.set(call.id,child);}
        const trace=traces.get(call.id);
        let args;
        try{args=JSON.parse(call.function.arguments);}catch{args=call.function.arguments;}
        const result=results.get(call.id);
        renderToolTrace(child,trace??{id:call.id,name:call.function.name,status:result!==undefined?'已返回（无执行记录）':pending?'等待执行':'执行记录暂不可用',arguments:args,detail:result});
        if(child!==next)tools.insertBefore(child,next);
        next=child.nextElementSibling;
      }
    }
  };
}
