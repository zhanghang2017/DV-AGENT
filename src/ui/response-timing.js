const activeStatuses=['pending','running','waiting_permission','waiting_user'];
export function formatResponseTime(elapsedMs,live=false){
  const tenths=Math.max(0,live?Math.floor(elapsedMs/1000)*10:Math.round(elapsedMs/100));
  const minutes=Math.floor(tenths/600),seconds=(tenths%600)/10;
  const value=live?String(seconds):seconds.toFixed(1);
  return `${minutes?`${minutes} 分 `:''}${value} 秒`;
}
export function responseTimingLabel(timing,live=false){
  if(!timing||!Number.isFinite(timing.elapsedMs)||timing.elapsedMs<0)return '';
  const suffix={waiting_permission:'等待授权',waiting_user:'等待确认',cancelled:'已停止',failed:'失败',interrupted:'已中断'}[timing.status];
  return `回答用时 ${formatResponseTime(timing.elapsedMs,live)}${suffix?` · ${suffix}`:''}`;
}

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
