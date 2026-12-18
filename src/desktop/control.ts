export function precheckError(message:string,code='INVALID_ARGUMENT'):Error&{code:string;executionStarted:boolean}{
  return Object.assign(new Error(message),{code,executionStarted:false});
}

export function bounded<T>(operation:Promise<T>,signal:AbortSignal,ms=30000):Promise<T>{
  return new Promise((resolve,reject)=>{
    let settled=false;
    const finish=(error:unknown,value?:T)=>{if(settled)return;settled=true;clearTimeout(timer);signal.removeEventListener('abort',abort);error?reject(error):resolve(value!);};
    const abort=()=>finish(new Error('已停止；已发出的操作可能已经生效'));
    const timer=setTimeout(()=>finish(Object.assign(new Error('工具超时，结果未知。请读取页面核实，不要自动重试写入操作。'),{code:'TOOL_TIMEOUT'})),ms);
    signal.addEventListener('abort',abort,{once:true});if(signal.aborted)abort();
    operation.then(value=>finish(null,value),error=>finish(error));
  });
}
