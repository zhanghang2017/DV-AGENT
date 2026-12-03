// Keep request locks independent of asynchronous application state events.
export function createComposer({status,getText,getFallbackText=()=>'',hasAttachments=()=>false,setText,submit,stop,configure,changed}){
  let submitting=false,stopping=false;
  const phase=()=>{
    if(stopping)return 'stopping';
    if(submitting)return 'submitting';
    const current=status();
    if(current.running)return 'running';
    if(!current.ready)return 'offline';
    return getText().trim()||getFallbackText()||hasAttachments()?'ready':'empty';
  };
  return {
    phase,
    async send(){
      if(phase()!=='ready')return;
      if(!status().hasModel){configure();return;}
      const draft=getText(),text=draft.trim()||getFallbackText();submitting=true;changed();
      try{await submit(text);if(getText()===draft)setText('');}
      finally{submitting=false;changed();}
    },
    async stop(){
      if(phase()!=='running'||!status().ready)return;
      stopping=true;changed();
      try{await stop();}finally{stopping=false;changed();}
    }
  };
}
