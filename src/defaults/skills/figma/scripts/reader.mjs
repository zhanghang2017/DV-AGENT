import {randomUUID} from 'node:crypto';
import {FigmaError,normalizeNodeId,parseLink} from './selection.cjs';
export {FigmaError} from './selection.cjs';

const API_ORIGIN='https://api.figma.com';
const MAX_RESPONSE_BYTES=8*1024*1024;
const MAX_PREVIEW_BYTES=4*1024*1024;
const MAX_LAYERS=200;
const PAGE_BYTES=20000;
const OUTLINE_BYTES=24000;
const OUTLINE_MAX_LINES=600;
const PNG_MAGIC=Buffer.from([0x89,0x50,0x4e,0x47,0x0d,0x0a,0x1a,0x0a]);
const VECTOR_TYPES=new Set(['VECTOR','LINE','STAR','POLYGON','BOOLEAN_OPERATION']);
const LAYOUT_CONTAINERS=new Set(['FRAME','GROUP','SECTION','COMPONENT','COMPONENT_SET','INSTANCE']);

const short=(value,max=120)=>typeof value==='string'?value.slice(0,max):undefined;
const round=value=>Math.round(value*100)/100;
function compact(obj){
  if(!obj||typeof obj!=='object'||Array.isArray(obj))return obj;
  const out={};
  for(const [k,v] of Object.entries(obj)){
    if(v===undefined||v===null)continue;
    if(Array.isArray(v)){if(v.length)out[k]=v;continue;}
    if(typeof v==='object'){const nested=compact(v);if(Object.keys(nested).length)out[k]=nested;continue;}
    out[k]=v;
  }
  return out;
}
function hasVisibleImageFill(node){
  return Array.isArray(node.fills)&&node.fills.some(paint=>paint.visible!==false&&paint.type==='IMAGE');
}
function isVisibleRenderable(node){
  if(node.visible===false||node.opacity===0)return false;
  const box=node.absoluteBoundingBox;
  if(box&&(!Number.isFinite(box.width)||!Number.isFinite(box.height)||box.width<=0||box.height<=0))return false;
  return true;
}
function isPureVectorSubtree(node,depth=0){
  if(hasVisibleImageFill(node)||node.type==='TEXT')return false;
  if(VECTOR_TYPES.has(node.type))return true;
  if(!Array.isArray(node.children)||!node.children.length||depth>8)return false;
  return node.children.every(child=>child.visible===false||isPureVectorSubtree(child,depth+1));
}
function bounds(node,origin){
  const box=node.absoluteBoundingBox;
  if(!box||![box.x,box.y,box.width,box.height].every(Number.isFinite))return undefined;
  return {x:round(box.x-(origin?.x??box.x)),y:round(box.y-(origin?.y??box.y)),width:round(box.width),height:round(box.height)};
}

function color(value){
  if(!value||![value.r,value.g,value.b].every(Number.isFinite))return undefined;
  const channel=n=>Math.round(Math.min(1,Math.max(0,n))*255).toString(16).padStart(2,'0');
  return {hex:'#'+channel(value.r)+channel(value.g)+channel(value.b),alpha:value.a??1};
}

function paints(values){
  if(!Array.isArray(values))return undefined;
  return values.filter(paint=>paint.visible!==false).slice(0,3).map(paint=>compact({
    type:paint.type,color:color(paint.color),opacity:paint.opacity!==1?paint.opacity:undefined,
    stops:paint.gradientStops?.slice(0,4).map(stop=>({position:stop.position,color:color(stop.color)})),
  }));
}

function summarize(node,origin){
  const font=node.style;
  return compact({
    id:node.id,name:short(node.name),type:node.type,bounds:bounds(node,origin),
    rotation:node.rotation?round(node.rotation):undefined,
    assetCandidate:hasVisibleImageFill(node)?true:undefined,
    text:short(node.characters,320),textTruncated:node.characters?.length>320||undefined,
    style:compact({
      fills:paints(node.fills),strokes:paints(node.strokes),strokeWeight:node.strokeWeight||undefined,
      opacity:node.opacity!==undefined&&node.opacity!==1?node.opacity:undefined,
      cornerRadius:node.cornerRadius||undefined,cornerRadii:node.rectangleCornerRadii,
      font:font&&compact({
        family:short(font.fontFamily),size:font.fontSize,weight:font.fontWeight,
        align:font.textAlignHorizontal,lineHeight:font.lineHeightPx,letterSpacing:font.letterSpacing,
      }),
    }),
  });
}

async function readJSON(response){
  if(!response.body)throw new FigmaError('Figma 返回了无效响应');
  const reader=response.body.getReader();
  const decoder=new TextDecoder();
  let received=0,body='';
  try{
    while(true){
      const {done,value}=await reader.read();
      if(done)break;
      received+=value.byteLength;
      if(received>MAX_RESPONSE_BYTES){
        await reader.cancel().catch(()=>{});
        throw new FigmaError('Figma 返回的数据过大，请使用更小的画板或局部图层链接');
      }
      body+=decoder.decode(value,{stream:true});
    }
    return JSON.parse(body+decoder.decode());
  }catch(error){
    if(error instanceof FigmaError)throw error;
    throw new FigmaError('未能读取 Figma 响应，请稍后重试');
  }finally{reader.releaseLock();}
}

export function createFigmaReader({token,fetcher=fetch}){
  // Keep a small bounded cache of snapshots keyed by query slot so interleaved calls do not clobber each other,
  // while re-reading the exact same slot invalidates its previous cursor.
  const snapshots=new Map();
  const byKey=new Map();
  const remember=(slot,snap)=>{
    const prev=snapshots.get(slot);
    if(prev)byKey.delete(prev.key);
    snapshots.set(slot,snap);
    byKey.set(snap.key,snap);
    if(snapshots.size>8){
      const oldestSlot=snapshots.keys().next().value;
      const oldest=snapshots.get(oldestSlot);
      snapshots.delete(oldestSlot);
      if(oldest)byKey.delete(oldest.key);
    }
    return snap;
  };
  async function get(path,params){
    if(!token)throw new FigmaError('请先在 DV-AGENT 设置中填写 Figma 个人访问令牌');
    const url=new URL(path,API_ORIGIN);
    url.search=new URLSearchParams(params).toString();
    let response;
    try{
      response=await fetcher(url,{method:'GET',headers:{'X-Figma-Token':token},redirect:'error',signal:AbortSignal.timeout(20000)});
    }catch{throw new FigmaError('无法连接 Figma API 或请求已超时');}
    if(!response.ok){
      await response.body?.cancel().catch(()=>{});
      const errors={401:'Figma 令牌无效或已过期，请更换令牌',403:'Figma 拒绝访问，请检查令牌有效期、file_content:read 权限和文件共享权限',404:'Figma 文件不存在或当前账号无权访问',429:'Figma 请求达到限额，请稍后重试'};
      throw new FigmaError(errors[response.status]??'Figma API 暂时无法读取该设计');
    }
    return readJSON(response);
  }

  async function listFrames({url}){
    const {fileKey,fileUrl}=parseLink(url);
    const data=await get('/v1/files/'+fileKey,{depth:'4'});
    if(!Array.isArray(data?.document?.children))throw new FigmaError('Figma 未返回有效的页面列表');
    const frames=[];
    let bytes=Buffer.byteLength(JSON.stringify({file:short(data.name),frames,truncated:true}));
    let truncated=false;
    function visit(parent,page){
      if(!Array.isArray(parent.children))return;
      for(const node of parent.children){
        if(node.visible===false)continue;
        if(frames.length>=MAX_LAYERS||bytes>PAGE_BYTES){truncated=true;break;}
        if(node.type==='SECTION')visit(node,page);
        if(node.type==='FRAME'||node.type==='COMPONENT'||node.type==='COMPONENT_SET'){
          const size=bounds(node);
          const frame={id:node.id,name:short(node.name),page,width:size?.width,height:size?.height,
            url:fileUrl+'?'+new URLSearchParams({'node-id':node.id})};
          bytes+=Buffer.byteLength(JSON.stringify(frame))+1;
          if(bytes>PAGE_BYTES){truncated=true;break;}
          frames.push(frame);
        }
      }
    }
    for(const page of data.document.children)visit(page,short(page.name));
    return {file:short(data.name),frames,truncated};
  }

  async function readOutline({url,nodeId,depth=6,query,region,cursor}={}){
    const {fileKey,selection}=parseLink(url);
    const id=normalizeNodeId(nodeId??selection);
    const parsedDepth=Math.min(8,Math.max(1,Math.trunc(Number(depth)||6)));
    const normalizedQuery=typeof query==='string'&&query.trim()?query.trim().toLowerCase():'';
    const parsedRegion=region&&typeof region==='object'&&[region.x,region.y,region.width,region.height].every(Number.isFinite)&&region.width>0&&region.height>0
      ?{x:Number(region.x),y:Number(region.y),width:Number(region.width),height:Number(region.height)}:null;
    let start=0,snap;
    const slot=JSON.stringify(['outline',fileKey,id,parsedDepth,normalizedQuery,parsedRegion]);
    if(cursor!==undefined){
      const match=typeof cursor==='string'&&/^([a-f\d-]{36}):(\d{1,8})$/.exec(cursor);
      snap=match?byKey.get(match[1]):null;
      if(!match||snap?.mode!=='outline'||snap.fileKey!==fileKey||snap.id!==id||snap.depth!==parsedDepth||snap.query!==normalizedQuery||JSON.stringify(snap.region)!==JSON.stringify(parsedRegion)){
        throw new FigmaError('Figma 分页游标已失效，请重新读取大纲');
      }
      start=Number(match[2]);
    }else{
      const data=await get('/v1/files/'+fileKey+'/nodes',{ids:id,depth:String(parsedDepth)});
      const node=data?.nodes?.[id]?.document;
      if(!node)throw new FigmaError('未找到指定的 Figma 节点，请检查画板链接或节点 ID');
      snap=remember(slot,{mode:'outline',key:randomUUID(),fileKey,id,depth:parsedDepth,query:normalizedQuery,region:parsedRegion,file:short(data.name),node});
    }
    const {key,file,node}=snap;
    const origin=node.absoluteBoundingBox;
    const frame=compact({id:node.id,name:short(node.name),type:node.type,bounds:bounds(node,origin)});
    const hasFilter=!!(normalizedQuery||parsedRegion);
    const keepIds=hasFilter?new Set():null;
    if(hasFilter){
      const intersects=(box,reg)=>!!box&&box.x<reg.x+reg.width&&box.x+box.width>reg.x&&box.y<reg.y+reg.height&&box.y+box.height>reg.y;
      const mark=(n,d)=>{
        if(!isVisibleRenderable(n))return false;
        const box=bounds(n,origin);
        const matchQ=!normalizedQuery||(n.name||'').toLowerCase().includes(normalizedQuery)||(n.type==='TEXT'&&(n.characters||'').toLowerCase().includes(normalizedQuery));
        const matchR=!parsedRegion||intersects(box,parsedRegion);
        let childHit=false;
        if(d<parsedDepth&&Array.isArray(n.children)&&!isPureVectorSubtree(n)){
          for(const c of n.children)if(mark(c,d+1))childHit=true;
        }
        const hit=(matchQ&&matchR)||childHit;
        if(hit)keepIds.add(n.id);
        return hit;
      };
      mark(node,0);
    }
    const lines=[];
    const items=[];
    let bytes=Buffer.byteLength(JSON.stringify({file,frame,outline:'',items:[],lineCount:999,truncated:true,nextCursor:key+':00000000'}));
    let index=0;
    for(const {child,depth:d,vectorGroup} of visibleLayers(node,{pruneVectors:true})){
      if(keepIds&&!keepIds.has(child.id))continue;
      if(index<start){index++;continue;}
      const box=bounds(child,origin);
      const imageFill=hasVisibleImageFill(child);
      const label=JSON.stringify(short(child.name,80)||'');
      const coords=box?` (${box.x},${box.y} ${box.width}x${box.height})`:'';
      const tags=(imageFill?' [img]':'')+(vectorGroup?` [vector×${child.children?.length||1}]`:'');
      const text=child.type==='TEXT'&&child.characters?` text:${JSON.stringify(short(child.characters,100))}`:'';
      const line=`${'  '.repeat(d-1)}[${child.id}] ${child.type} ${label}${coords}${tags}${text}`;
      const item={id:child.id,name:short(child.name,80)||''};
      const delta=Buffer.byteLength(line)+1+Buffer.byteLength(JSON.stringify(item))+1;
      if(lines.length>=OUTLINE_MAX_LINES||bytes+delta>OUTLINE_BYTES){
        if(!lines.length)throw new FigmaError('Figma 大纲数据过大，请减小 depth 或使用 query/region 过滤');
        return compact({file,frame,outline:lines.join('\n'),items,lineCount:lines.length,truncated:true,nextCursor:key+':'+index});
      }
      lines.push(line);
      items.push(item);
      bytes+=delta;
      index++;
    }
    if(start&&start>=index)throw new FigmaError('Figma 分页游标无效，请重新读取大纲');
    return compact({file,frame,outline:lines.join('\n'),items,lineCount:lines.length,truncated:false});
  }

  async function readFrame({url,nodeId,cursor,depth}){
    const {fileKey,selection}=parseLink(url);
    const id=normalizeNodeId(nodeId??selection);
    const parsedDepth=depth===undefined?undefined:Math.min(6,Math.max(1,Math.trunc(Number(depth)||1)));
    let start=0,snap;
    const slot=JSON.stringify(['frame',fileKey,id,parsedDepth??null]);
    if(cursor!==undefined){
      const match=typeof cursor==='string'&&/^([a-f\d-]{36}):(\d{1,8})$/.exec(cursor);
      snap=match?byKey.get(match[1]):null;
      if(!match||snap?.mode!=='frame'||snap.fileKey!==fileKey||snap.id!==id||snap.depth!==parsedDepth){
        throw new FigmaError('Figma 分页游标已失效，请重新读取画板');
      }
      start=Number(match[2]);
    }else{
      const params={ids:id,...(parsedDepth?{depth:String(parsedDepth)}:{})};
      const data=await get('/v1/files/'+fileKey+'/nodes',params);
      const node=data?.nodes?.[id]?.document;
      if(!node)throw new FigmaError('未找到指定的 Figma 节点，请检查画板链接或节点 ID');
      snap=remember(slot,{mode:'frame',key:randomUUID(),fileKey,id,depth:parsedDepth,file:short(data.name),node});
    }
    const {key,file,node}=snap;
    const origin=node.absoluteBoundingBox;
    const frame=summarize(node,origin);
    const layers=[];
    let bytes=Buffer.byteLength(JSON.stringify({file,frame,layers,truncated:true,nextCursor:key+':00000000'}));
    let index=0;
    for(const {child,parentId,depth:d,vectorGroup} of visibleLayers(node,{pruneVectors:true})){
      if(index<start){index++;continue;}
      const layer=compact({...summarize(child,origin),parentId,depth:d,vectorGroup:vectorGroup?true:undefined,childCount:vectorGroup&&child.children?.length?child.children.length:undefined});
      bytes+=Buffer.byteLength(JSON.stringify(layer))+1;
      if(layers.length>=MAX_LAYERS||bytes>PAGE_BYTES){
        if(!layers.length)throw new FigmaError('Figma 图层数据过大，请使用更小的局部图层链接');
        return {file,frame,layers,truncated:true,nextCursor:key+':'+index};
      }
      layers.push(layer);
      index++;
    }
    if(start&&start>=index)throw new FigmaError('Figma 分页游标无效，请重新读取画板');
    return {file,frame,layers,truncated:false};
  }

  async function renderPreview({url,nodeId,scale=0.5}={}){
    const {fileKey,selection}=parseLink(url);
    const id=normalizeNodeId(nodeId??selection);
    const parsedScale=Math.min(2,Math.max(0.25,Number(scale)||0.5));
    const data=await get('/v1/images/'+fileKey,{ids:id,format:'png',scale:String(parsedScale)});
    const downloadUrl=data?.images?.[id];
    if(typeof downloadUrl!=='string'||!downloadUrl)throw new FigmaError('Figma 无法渲染该画板或图层，请检查节点是否存在且可见');
    let response;
    try{
      response=await fetcher(new URL(downloadUrl),{method:'GET',redirect:'error',signal:AbortSignal.timeout(20000)});
    }catch{throw new FigmaError('无法下载 Figma 预览图或请求已超时');}
    if(!response.ok||!response.body||Number(response.headers.get('content-length'))>MAX_PREVIEW_BYTES){
      await response.body?.cancel().catch(()=>{});
      throw new FigmaError('Figma 预览图获取失败或体积过大，请适当调低 scale');
    }
    const reader=response.body.getReader();
    const buffer=Buffer.allocUnsafe(MAX_PREVIEW_BYTES);
    let size=0;
    try{
      while(true){
        const {done,value}=await reader.read();
        if(done)break;
        if(size+value.byteLength>MAX_PREVIEW_BYTES){
          await reader.cancel().catch(()=>{});
          throw new FigmaError('Figma 预览图体积超过 4 MB，请调低 scale');
        }
        buffer.set(value,size);
        size+=value.byteLength;
      }
    }finally{reader.releaseLock();}
    if(size<8||!buffer.subarray(0,8).equals(PNG_MAGIC))throw new FigmaError('Figma 返回的预览图不是有效的 PNG 格式');
    return {fileKey,nodeId:id,scale:parsedScale,mimeType:'image/png',bytes:size,data:buffer.subarray(0,size).toString('base64')};
  }

  async function exportImage({url,nodeId,scale='1'}){
    const {fileKey,selection}=parseLink(url);
    const id=normalizeNodeId(nodeId??selection);
    const parsedScale=Math.min(4,Math.max(0.5,Number(scale)||1));
    const data=await get('/v1/images/'+fileKey,{ids:id,format:'png',scale:String(parsedScale)});
    const downloadUrl=data?.images?.[id];
    if(typeof downloadUrl!=='string'||!downloadUrl)throw new FigmaError('Figma 无法渲染该画板或图层，请检查节点是否存在且可见');
    return {downloadUrl,filename:`figma-${fileKey.slice(0,12)}-${id.replaceAll(':','-').replaceAll(';','-').slice(0,100)}.png`};
  }

  return {listFrames,readOutline,readFrame,renderPreview,exportImage};
}

function* visibleLayers(root,{pruneVectors=false}={}){
  const stack=[{parent:root,depth:1,index:0}];
  while(stack.length){
    const current=stack.at(-1);
    const child=current.parent.children?.[current.index++];
    if(!child){stack.pop();continue;}
    if(!isVisibleRenderable(child))continue;
    const vectorGroup=pruneVectors&&isPureVectorSubtree(child);
    yield {child,parentId:current.parent.id,depth:current.depth,vectorGroup};
    if(!vectorGroup&&child.children?.length)stack.push({parent:child,depth:current.depth+1,index:0});
  }
}
