const api=window.agentBrowser;
let drag=null;

api.onEvent(event=>{
  if(event?.type==='side-drag-start'){
    drag={startScreenX:Number(event.startScreenX)||0,startWidth:Number(event.startWidth)||480};
  }else if(event?.type==='side-drag-stop'){
    drag=null;
  }
});

window.addEventListener('mouseup',()=>{
  if(!drag)return;
  drag=null;
  void api.invoke('side.resize.end',{}).catch(()=>{});
});

window.addEventListener('keydown',event=>{
  if(event.key==='Escape'&&drag){
    event.preventDefault();
    const startWidth=drag.startWidth;
    drag=null;
    void api.invoke('side.resize.end',{width:startWidth,cancel:true}).catch(()=>{});
  }
});
