const dialog=document.getElementById('history-delete');
const cancel=document.getElementById('history-delete-cancel');
let requestId;

window.agentBrowser.onEvent(event=>{
  if(event.type!=='history-confirmation')return;
  requestId=event.id;
  document.getElementById('history-delete-title').textContent=event.title;
  document.getElementById('history-delete-text').textContent=event.detail;
  if(!dialog.open)dialog.showModal();
  cancel.focus({preventScroll:true});
  void window.agentBrowser.invoke('history.confirm.ready',{id:requestId}).catch(()=>{});
});

function respond(confirmed){
  const id=requestId;
  requestId=undefined;
  dialog.close();
  void window.agentBrowser.invoke('history.confirm.respond',{id,confirmed}).catch(()=>{});
}

dialog.querySelector('form').addEventListener('submit',event=>{
  event.preventDefault();
  respond(event.submitter?.value==='delete');
});
dialog.addEventListener('cancel',event=>{
  event.preventDefault();
  respond(false);
});
