import {icon} from './icons.js';

const api=window.agentBrowser;
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function formatBytes(bytes){
  if(!bytes)return '0 B';
  const units=['B','KB','MB','GB'];let i=0,v=bytes;
  while(v>=1024&&i<units.length-1){v/=1024;i++;}
  return `${v>=10||i===0?Math.round(v):v.toFixed(1)} ${units[i]}`;
}
function render(list){
  $('downloads-clear').hidden=!list.some(item=>item.state!=='progressing');
  $('downloads-list').innerHTML=list.length?list.map(d=>{
    const pct=d.totalBytes>0?Math.min(100,Math.round(d.receivedBytes/d.totalBytes*100)):0;
    const status=d.state==='progressing'?(d.totalBytes>0?`${formatBytes(d.receivedBytes)} / ${formatBytes(d.totalBytes)} (${pct}%)`:`${formatBytes(d.receivedBytes)}`):d.state==='completed'?formatBytes(d.totalBytes||d.receivedBytes):d.state==='cancelled'?'已取消':'下载中断';
    const actions=d.state==='progressing'?`<button type="button" data-download-cancel="${esc(d.id)}">取消</button>`:d.state==='completed'?`<button type="button" data-download-open="${esc(d.id)}">打开</button><button type="button" data-download-reveal="${esc(d.id)}" title="在文件夹中显示">${icon('folder')}</button>`:`<button type="button" data-download-reveal="${esc(d.id)}" title="在文件夹中显示">${icon('folder')}</button>`;
    return `<div class="download-item"><div class="download-info"><div class="download-name" title="${esc(d.filename)}">${esc(d.filename)}</div><div class="download-meta">${status}</div>${d.state==='progressing'&&d.totalBytes>0?`<progress class="download-bar" max="100" value="${pct}" aria-label="下载进度"></progress>`:''}</div><div class="download-actions">${actions}</div></div>`;
  }).join(''):'<div class="download-empty">暂无下载记录</div>';
}
async function refresh(){
  const state=await api.invoke('state');
  render(state?.downloads??[]);
}
$('downloads-clear').onclick=()=>api.invoke('download.clear').catch(()=>{});
document.addEventListener('click',e=>{
  const b=e.target.closest('button');if(!b)return;const d=b.dataset;
  if(d.downloadCancel)void api.invoke('download.cancel',{id:d.downloadCancel}).catch(()=>{});
  if(d.downloadOpen)void api.invoke('download.open',{id:d.downloadOpen}).catch(()=>{});
  if(d.downloadReveal)void api.invoke('download.reveal',{id:d.downloadReveal}).catch(()=>{});
});
document.addEventListener('keydown',e=>{
  if(e.key==='Escape')void api.invoke('downloads.toggle',{open:false}).catch(()=>{});
});
new ResizeObserver(()=>{
  const height=Math.ceil($('downloads-menu').getBoundingClientRect().height);
  if(height>0)void api.invoke('downloads.resize',{height}).catch(()=>{});
}).observe($('downloads-menu'));
api.onEvent(()=>void refresh().catch(()=>{}));
void refresh().catch(()=>{});
