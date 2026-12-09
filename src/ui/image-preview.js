const api=window.agentBrowser;
const backdrop=document.getElementById('preview-backdrop');
const image=document.getElementById('preview-image');
const close=()=>{
  image.removeAttribute('src');
  void api.invoke('image.preview.close').catch(()=>{});
};
backdrop.addEventListener('click',event=>{if(event.target===backdrop)close();});
document.addEventListener('keydown',event=>{if(event.key==='Escape')close();});
api.onEvent(event=>{
  if(event?.type==='image-preview'&&event.url){
    image.alt=event.name||'图片预览';
    image.src=event.url;
  }else if(event?.type==='image-preview-clear'){
    image.removeAttribute('src');
  }
});
