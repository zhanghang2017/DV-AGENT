// Keep decrypted values inside the open editor and discard outdated reads.
export function createCredentialEditor({input,submit,status,read}){
  let revision=0,initial='',loading=false;
  const setLoading=value=>{loading=value;input.disabled=value;submit.disabled=value;};
  function reset(){revision++;initial='';input.value='';status.textContent='';setLoading(false);}
  async function load(id){
    reset();if(!id)return;
    const current=revision;setLoading(true);status.textContent='正在读取已保存的凭据…';
    try{
      const value=await read(id);
      if(current!==revision)return;
      initial=value;input.value=value;status.textContent='';
    }catch{
      if(current===revision)status.textContent='读取失败，可重新打开重试，或填写新的凭据。留空保留现有配置。';
    }finally{if(current===revision)setLoading(false);}
  }
  return {load,reset,get loading(){return loading;},get changed(){return input.value!==initial;}};
}
