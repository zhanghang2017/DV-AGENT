const entities={'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'};

export const escapeHTML=value=>String(value??'').replace(/[&<>"']/g,char=>entities[char]);

export function formatBytes(bytes=0){
  const n=Math.max(0,Number(bytes)||0);
  if(!n)return '0 B';
  const units=['B','KB','MB','GB'];let i=0,v=n;
  while(v>=1024&&i<units.length-1){v/=1024;i++;}
  return `${v>=10||i===0?Math.round(v):v.toFixed(1)} ${units[i]}`;
}

export function reconcileChildren(parent,children){
  let next=parent.firstChild;
  for(const child of children){
    if(child!==next)parent.insertBefore(child,next);
    next=child.nextSibling;
  }
  while(next){const obsolete=next;next=next.nextSibling;obsolete.remove();}
}
