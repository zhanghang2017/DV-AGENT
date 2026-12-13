const activeStatuses=['pending','running','waiting_permission','waiting_user'];
// Anchor interpolation to the renderer's monotonic clock, never Date.now().
export function createResponseTimer({onTick,now=()=>performance.now(),start=setInterval,stop=clearInterval}){
  let sample=null,anchor=0,key='',interval=null;
  return {
    observe(run,chatId){
      const timing=run?.timing;
      if(!run||!activeStatuses.includes(run.status)||!Number.isFinite(timing?.elapsedMs)){
        sample=null;key='';
      }else{
        const nextKey=`${run.runId}:${run.status}:${timing.sampledAt}:${timing.elapsedMs}`;
        if(key!==nextKey){sample={...timing,status:run.status,runId:run.runId,chatId:run.chatId};anchor=now();key=nextKey;}
      }
      const visible=sample?.chatId===chatId;
      if(visible&&interval===null)interval=start(onTick,1000);
      if(!visible&&interval!==null){stop(interval);interval=null;}
    },
    current(){
      if(!sample)return null;
      return {...sample,elapsedMs:sample.elapsedMs+(sample.status==='waiting_permission'?0:Math.max(0,now()-anchor))};
    },
    dispose(){if(interval!==null)stop(interval);interval=null;sample=null;key='';}
  };
}
