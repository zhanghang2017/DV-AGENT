import {randomUUID} from 'node:crypto';
import {FigmaError,normalizeNodeId,parseLink} from './selection.cjs';
export {FigmaError} from './selection.cjs';

const API_ORIGIN='https://api.figma.com';
const MAX_RESPONSE_BYTES=8*1024*1024;
const MAX_PREVIEW_BYTES=4*1024*1024;
const MAX_LAYERS=200;
const PAGE_BYTES=11000;
const OUTLINE_BYTES=11000;
const OUTLINE_MAX_LINES=600;
const PNG_MAGIC=Buffer.from([0x89,0x50,0x4e,0x47,0x0d,0x0a,0x1a,0x0a]);
const VECTOR_TYPES=new Set(['VECTOR','LINE','STAR','POLYGON','BOOLEAN_OPERATION']);
const LAYOUT_CONTAINERS=new Set(['FRAME','GROUP','SECTION','COMPONENT','COMPONENT_SET','INSTANCE']);
const GENERIC_WRAPPER_NAME=/^(Frame|Group|Container|容器|分组)\s*\d*$/i;
const FLEX_JUSTIFY={MIN:'flex-start',CENTER:'center',MAX:'flex-end',SPACE_BETWEEN:'space-between'};
const FLEX_ALIGN={MIN:'flex-start',CENTER:'center',MAX:'flex-end',BASELINE:'baseline'};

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

function paints(values,{omitTranslatedLinear=false}={}){
  if(!Array.isArray(values))return undefined;
  return values
    .filter(paint=>paint.visible!==false&&!(omitTranslatedLinear&&paint.type==='GRADIENT_LINEAR'))
    .slice(0,3)
    .map(paint=>compact({
      type:paint.type,color:color(paint.color),opacity:paint.opacity!==1?round(paint.opacity):undefined,
      stops:paint.gradientStops?.slice(0,4).map(stop=>({position:round(stop.position),color:color(stop.color)})),
    }));
}

function rgbaStr(c,paintOpacity=1){
  if(!c||![c.r,c.g,c.b].every(Number.isFinite))return undefined;
  const r=Math.round(Math.min(1,Math.max(0,c.r))*255);
  const g=Math.round(Math.min(1,Math.max(0,c.g))*255);
  const b=Math.round(Math.min(1,Math.max(0,c.b))*255);
  const a=round((c.a??1)*(paintOpacity??1));
  return a>=1?`rgb(${r}, ${g}, ${b})`:`rgba(${r}, ${g}, ${b}, ${a})`;
}

function translateCss(node){
  const css={};
  const unsupported=[];
  const visFills=Array.isArray(node.fills)?node.fills.filter(p=>p.visible!==false):[];
  for(const paint of visFills){
    if(paint.type==='GRADIENT_LINEAR'){
      const h=paint.gradientHandlePositions;
      const stops=Array.isArray(paint.gradientStops)?paint.gradientStops:[];
      if(Array.isArray(h)&&h.length>=2&&stops.length>=2){
        const dx=h[1].x-h[0].x,dy=h[1].y-h[0].y;
        const deg=round((Math.atan2(dy,dx)*180/Math.PI)+90);
        const stopStr=stops.map(s=>`${rgbaStr(s.color,paint.opacity)??'transparent'} ${round((s.position??0)*100)}%`).join(', ');
        css.background=css.background?`${css.background}, linear-gradient(${deg}deg, ${stopStr})`:`linear-gradient(${deg}deg, ${stopStr})`;
      }else{
        unsupported.push('fill:GRADIENT_LINEAR(incomplete_handles)');
      }
    }else if(paint.type&&paint.type!=='SOLID'&&paint.type!=='IMAGE'){
      unsupported.push(`fill:${paint.type}`);
    }
  }
  const visEffects=Array.isArray(node.effects)?node.effects.filter(e=>e.visible!==false):[];
  const shadows=[];
  for(const eff of visEffects){
    if(eff.type==='DROP_SHADOW'||eff.type==='INNER_SHADOW'){
      const inset=eff.type==='INNER_SHADOW'?'inset ':'';
      const x=round(eff.offset?.x??0),y=round(eff.offset?.y??0),blur=round(eff.radius??0),spread=round(eff.spread??0);
      const col=rgbaStr(eff.color)??'rgba(0, 0, 0, 0.25)';
      shadows.push(`${inset}${x}px ${y}px ${blur}px ${spread}px ${col}`);
    }else if(eff.type==='BACKGROUND_BLUR'){
      css.backdropFilter=`blur(${round(eff.radius??0)}px)`;
    }else if(eff.type==='LAYER_BLUR'){
      css.filter=`blur(${round(eff.radius??0)}px)`;
    }else if(eff.type){
      unsupported.push(`effect:${eff.type}`);
    }
  }
  if(shadows.length)css.boxShadow=shadows.join(', ');
  if(node.layoutMode==='HORIZONTAL'||node.layoutMode==='VERTICAL'){
    css.display='flex';
    css.flexDirection=node.layoutMode==='HORIZONTAL'?'row':'column';
    if(Number.isFinite(node.itemSpacing)&&node.itemSpacing>0)css.gap=`${round(node.itemSpacing)}px`;
    const pt=node.paddingTop??0,pr=node.paddingRight??0,pb=node.paddingBottom??0,pl=node.paddingLeft??0;
    if(pt||pr||pb||pl)css.padding=`${round(pt)}px ${round(pr)}px ${round(pb)}px ${round(pl)}px`;
    if(FLEX_JUSTIFY[node.primaryAxisAlignItems])css.justifyContent=FLEX_JUSTIFY[node.primaryAxisAlignItems];
    if(FLEX_ALIGN[node.counterAxisAlignItems])css.alignItems=FLEX_ALIGN[node.counterAxisAlignItems];
    if(node.layoutWrap==='WRAP')css.flexWrap='wrap';
  }
  if(node.clipsContent)css.overflow='hidden';
  if(node.blendMode&&node.blendMode!=='PASS_THROUGH'&&node.blendMode!=='NORMAL'){
    unsupported.push(`blendMode:${node.blendMode}`);
  }
  return {css:Object.keys(css).length?css:undefined,unsupportedCss:unsupported.length?unsupported:undefined};
}

function summarize(node,origin){
  const font=node.style;
  const {css,unsupportedCss}=translateCss(node);
  const omitTranslatedLinear=Boolean(css?.background&&!unsupportedCss?.some(u=>u.startsWith('fill:GRADIENT_LINEAR')));
  const rawEffects=Array.isArray(node.effects)?node.effects.filter(e=>e.visible!==false).slice(0,4).map(e=>compact({type:e.type,radius:e.radius,spread:e.spread,offset:e.offset,color:color(e.color)})):undefined;
  const radii=Array.isArray(node.rectangleCornerRadii)&&node.rectangleCornerRadii.some(r=>r>0)&&!(node.cornerRadius&&node.rectangleCornerRadii.every(r=>r===node.cornerRadius))
    ?node.rectangleCornerRadii.map(round):undefined;
  return compact({
    id:node.id,name:short(node.name),type:node.type,bounds:bounds(node,origin),
    rotation:node.rotation?round(node.rotation):undefined,
    assetCandidate:hasVisibleImageFill(node)?true:undefined,
    text:short(node.characters,320),textTruncated:node.characters?.length>320||undefined,
    style:compact({
      fills:paints(node.fills,{omitTranslatedLinear}),strokes:paints(node.strokes),strokeWeight:node.strokeWeight?round(node.strokeWeight):undefined,
      effects:unsupportedCss?.length?rawEffects:undefined,
      blendMode:node.blendMode&&node.blendMode!=='PASS_THROUGH'&&node.blendMode!=='NORMAL'?node.blendMode:undefined,
      opacity:node.opacity!==undefined&&node.opacity!==1?round(node.opacity):undefined,
      cornerRadius:node.cornerRadius?round(node.cornerRadius):undefined,cornerRadii:radii,
      font:font&&compact({
        family:short(font.fontFamily),size:font.fontSize?round(font.fontSize):undefined,weight:font.fontWeight,
        align:font.textAlignHorizontal&&font.textAlignHorizontal!=='LEFT'?font.textAlignHorizontal:undefined,
        lineHeight:Number.isFinite(font.lineHeightPx)?round(font.lineHeightPx):undefined,
        letterSpacing:Number.isFinite(font.letterSpacing)&&font.letterSpacing!==0?round(font.letterSpacing):undefined,
      }),
      css,
      unsupportedCss,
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
    snapshots.delete(slot);
    snapshots.set(slot,{...snap,slot});
    byKey.set(snap.key,snapshots.get(slot));
    if(snapshots.size>32){
      const oldestSlot=snapshots.keys().next().value;
      const oldest=snapshots.get(oldestSlot);
      snapshots.delete(oldestSlot);
      if(oldest)byKey.delete(oldest.key);
    }
    return snapshots.get(slot);
  };
  const lookupCursor=(key)=>{
    const hit=byKey.get(key);
    if(!hit)return null;
    if(hit.slot&&snapshots.has(hit.slot)){
      snapshots.delete(hit.slot);
      snapshots.set(hit.slot,hit);
    }
    return hit;
  };
  async function get(path,params){
    if(!token)throw new FigmaError('请填写 Figma 个人访问令牌（FIGMA_ACCESS_TOKEN）');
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
    const {fileKey,fileUrl,selection}=parseLink(url);
    const data=await get('/v1/files/'+fileKey,{depth:'4'});
    if(!Array.isArray(data?.document?.children))throw new FigmaError('Figma 未返回有效的页面列表');
    const frames=[];
    const topLevelNodes=[];
    let bytes=Buffer.byteLength(JSON.stringify({file:short(data.name),frames,truncated:true}));
    let truncated=false;
    function visit(parent,page){
      if(!Array.isArray(parent.children))return;
      for(const node of parent.children){
        if(node.visible===false)continue;
        if(node.type==='SECTION')visit(node,page);
        if(node.type==='FRAME'||node.type==='COMPONENT'||node.type==='COMPONENT_SET'){
          topLevelNodes.push(node);
          if(frames.length>=MAX_LAYERS||bytes>PAGE_BYTES){truncated=true;continue;}
          const size=bounds(node);
          const frame={id:node.id,name:short(node.name),page,width:size?.width,height:size?.height,
            url:fileUrl+'?'+new URLSearchParams({'node-id':node.id})};
          bytes+=Buffer.byteLength(JSON.stringify(frame))+1;
          if(bytes>PAGE_BYTES){truncated=true;continue;}
          frames.push(frame);
        }
      }
    }
    for(const page of data.document.children)visit(page,short(page.name));
    if(!selection){
      return {file:short(data.name),frames,truncated};
    }
    const id=normalizeNodeId(selection);
    const topFrame=frames.find(f=>f.id===id);
    const topCanvas=topFrame?null:data.document.children.find(p=>p.id===id);
    if(topFrame||topCanvas){
      const targetNode=topFrame??{
        id:topCanvas.id,
        name:short(topCanvas.name),
        type:'CANVAS',
        url:fileUrl+'?'+new URLSearchParams({'node-id':topCanvas.id}),
      };
      return {file:short(data.name),scope:'top_level_frame',targetNode,frames,truncated};
    }
    const nodeData=await get('/v1/files/'+fileKey+'/nodes',{ids:id,depth:'1'});
    const node=nodeData?.nodes?.[id]?.document;
    if(!node)throw new FigmaError('未找到指定的 Figma 节点，请检查画板链接或节点 ID');
    const box=node.absoluteBoundingBox;
    const findInSubtree=(root,targetId)=>{
      if(!root||typeof root!=='object')return false;
      if(root.id===targetId)return true;
      return Array.isArray(root.children)&&root.children.some(c=>findInSubtree(c,targetId));
    };
    let parentNode=topLevelNodes.find(top=>findInSubtree(top,id))??null;
    if(!parentNode&&box){
      const cx=box.x+box.width/2,cy=box.y+box.height/2;
      parentNode=topLevelNodes.find(top=>{
        const pb=top.absoluteBoundingBox;
        return pb&&cx>=pb.x&&cx<=pb.x+pb.width&&cy>=pb.y&&cy<=pb.y+pb.height;
      })??null;
    }
    const pBox=parentNode?.absoluteBoundingBox;
    let positionHint,boundsInParent;
    if(pBox&&box&&pBox.width>0&&pBox.height>0){
      const relX=(box.x+box.width/2-pBox.x)/pBox.width;
      const relY=(box.y+box.height/2-pBox.y)/pBox.height;
      const v=relY<0.35?'top':relY>0.65?'bottom':'middle';
      const h=relX<0.35?'left':relX>0.65?'right':'center';
      positionHint=v==='middle'&&h==='center'?'center':`${v}-${h}`;
      boundsInParent={x:round(box.x-pBox.x),y:round(box.y-pBox.y),width:round(box.width),height:round(box.height)};
    }
    const parentFrame=parentNode?compact({
      id:parentNode.id,
      name:short(parentNode.name),
      width:pBox?round(pBox.width):undefined,
      height:pBox?round(pBox.height):undefined,
    }):undefined;
    const targetNode=compact({
      id:node.id,
      name:short(node.name),
      type:node.type,
      bounds:bounds(node),
      absoluteBounds:box?{x:round(box.x),y:round(box.y),width:round(box.width),height:round(box.height)}:undefined,
      boundsInParent,
      positionHint,
      url:fileUrl+'?'+new URLSearchParams({'node-id':node.id}),
    });
    return {file:short(data.name),scope:'partial_node',targetNode,...(parentFrame?{parentFrame}:{}),frames:[],truncated:false};
  }

  async function readOutline({url,nodeId,depth,query,region,cursor}={}){
    const {fileKey,selection}=parseLink(url);
    const explicitNodeId=(nodeId??selection)!==undefined?normalizeNodeId(nodeId??selection):undefined;
    const explicitDepth=depth!==undefined?Math.min(8,Math.max(1,Math.trunc(Number(depth)||6))):undefined;
    const explicitQuery=query!==undefined?(typeof query==='string'&&query.trim()?query.trim().toLowerCase():''):undefined;
    const explicitRegion=region!==undefined
      ?(region&&typeof region==='object'&&[region.x,region.y,region.width,region.height].every(Number.isFinite)&&region.width>0&&region.height>0
        ?{x:Number(region.x),y:Number(region.y),width:Number(region.width),height:Number(region.height)}:null)
      :undefined;
    let id,parsedDepth,normalizedQuery,parsedRegion;
    let start=0,snap;
    if(cursor!==undefined){
      const match=typeof cursor==='string'&&/^([a-f\d-]{36}):(\d{1,8})$/.exec(cursor);
      snap=match?lookupCursor(match[1]):null;
      if(!match||!snap){
        throw new FigmaError('Figma 分页游标已失效，请重新读取大纲');
      }
      if(snap.mode!=='outline'){
        throw new FigmaError('该分页游标属于 figma_read_frame，请改用 figma_read_frame 传入相同 cursor 继续翻页');
      }
      if(snap.fileKey!==fileKey){
        throw new FigmaError(`Figma 分页游标参数冲突：当前 url 指向文件 ${fileKey}，与首页游标文件 ${snap.fileKey} 不一致`);
      }
      if(explicitNodeId!==undefined&&explicitNodeId!==snap.id){
        throw new FigmaError(`Figma 分页游标参数冲突：nodeId=${explicitNodeId} 与首页游标 ${snap.id} 不一致，续读时请省略或保持一致`);
      }
      if(explicitDepth!==undefined&&explicitDepth!==snap.depth){
        throw new FigmaError(`Figma 分页游标参数冲突：depth=${explicitDepth} 与首页游标 ${snap.depth} 不一致，续读时请省略或保持一致`);
      }
      if(explicitQuery!==undefined&&explicitQuery!==snap.query){
        throw new FigmaError(`Figma 分页游标参数冲突：query 与首页游标不一致，续读时请省略或保持一致`);
      }
      if(explicitRegion!==undefined&&JSON.stringify(explicitRegion)!==JSON.stringify(snap.region)){
        throw new FigmaError(`Figma 分页游标参数冲突：region 与首页游标不一致，续读时请省略或保持一致`);
      }
      id=snap.id;
      parsedDepth=snap.depth;
      normalizedQuery=snap.query;
      parsedRegion=snap.region;
      start=Number(match[2]);
    }else{
      id=normalizeNodeId(nodeId??selection);
      parsedDepth=explicitDepth??6;
      normalizedQuery=explicitQuery??'';
      parsedRegion=explicitRegion??null;
      const slot=JSON.stringify(['outline',fileKey,id,parsedDepth,normalizedQuery,parsedRegion]);
      const data=await get('/v1/files/'+fileKey+'/nodes',{ids:id,depth:String(parsedDepth)});
      const node=data?.nodes?.[id]?.document;
      if(!node)throw new FigmaError('未找到指定的 Figma 节点，请检查画板链接或节点 ID');
      snap=remember(slot,{mode:'outline',key:randomUUID(),fileKey,id,depth:parsedDepth,query:normalizedQuery,region:parsedRegion,file:short(data.name),node});
    }
    const {key,file,node}=snap;
    const origin=node.absoluteBoundingBox;
    const absoluteBounds=origin?{x:round(origin.x),y:round(origin.y),width:round(origin.width),height:round(origin.height)}:undefined;
    const frame=compact({id:node.id,name:short(node.name),type:node.type,bounds:bounds(node,origin),absoluteBounds});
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
    let chunks;
    if(!start&&!hasFilter&&Array.isArray(node.children)){
      chunks=node.children.filter(isVisibleRenderable).map(c=>compact({
        id:c.id,name:short(c.name,80)||'',type:c.type,bounds:bounds(c,origin),
        childCount:Array.isArray(c.children)?c.children.filter(isVisibleRenderable).length||undefined:undefined,
      })).sort((a,b)=>(a.bounds?.y??0)-(b.bounds?.y??0)||(a.bounds?.x??0)-(b.bounds?.x??0)).slice(0,24);
    }
    return compact({file,frame,chunks,outline:lines.join('\n'),items,lineCount:lines.length,truncated:false});
  }

  async function readFrame({url,nodeId,cursor,depth,withPreview=false}){
    const {fileKey,selection}=parseLink(url);
    const explicitNodeId=(nodeId??selection)!==undefined?normalizeNodeId(nodeId??selection):undefined;
    const explicitDepth=depth===undefined?undefined:Math.min(6,Math.max(1,Math.trunc(Number(depth)||1)));
    let id,parsedDepth;
    let start=0,snap;
    if(cursor!==undefined){
      const match=typeof cursor==='string'&&/^([a-f\d-]{36}):(\d{1,8})$/.exec(cursor);
      snap=match?lookupCursor(match[1]):null;
      if(!match||!snap){
        throw new FigmaError('Figma 分页游标已失效，请重新读取画板');
      }
      if(snap.mode!=='frame'){
        throw new FigmaError('该分页游标属于 figma_outline，请改用 figma_outline 传入相同 cursor 继续翻页');
      }
      if(snap.fileKey!==fileKey){
        throw new FigmaError(`Figma 分页游标参数冲突：当前 url 指向文件 ${fileKey}，与首页游标文件 ${snap.fileKey} 不一致`);
      }
      if(explicitNodeId!==undefined&&explicitNodeId!==snap.id){
        throw new FigmaError(`Figma 分页游标参数冲突：nodeId=${explicitNodeId} 与首页游标 ${snap.id} 不一致，续读时请省略或保持一致`);
      }
      if(explicitDepth!==undefined&&explicitDepth!==snap.depth){
        throw new FigmaError(`Figma 分页游标参数冲突：depth=${explicitDepth} 与首页游标 ${snap.depth??'不限'} 不一致，续读时请省略或保持一致`);
      }
      id=snap.id;
      parsedDepth=snap.depth;
      start=Number(match[2]);
    }else{
      id=normalizeNodeId(nodeId??selection);
      parsedDepth=explicitDepth;
      const slot=JSON.stringify(['frame',fileKey,id,parsedDepth??null]);
      const params={ids:id,...(parsedDepth?{depth:String(parsedDepth)}:{})};
      const data=await get('/v1/files/'+fileKey+'/nodes',params);
      const node=data?.nodes?.[id]?.document;
      if(!node)throw new FigmaError('未找到指定的 Figma 节点，请检查画板链接或节点 ID');
      snap=remember(slot,{mode:'frame',key:randomUUID(),fileKey,id,depth:parsedDepth,file:short(data.name),node});
    }
    const {key,file,node}=snap;
    const origin=node.absoluteBoundingBox;
    const absoluteBounds=origin?{x:round(origin.x),y:round(origin.y),width:round(origin.width),height:round(origin.height)}:undefined;
    const frame=compact({...summarize(node,origin),absoluteBounds});
    const layers=[];
    let bytes=Buffer.byteLength(JSON.stringify({file,frame,layers,truncated:true,nextCursor:key+':00000000'}));
    let index=0;
    let preview,previewError;
    if(withPreview&&cursor===undefined){
      try{
        preview=await renderPreview({url,nodeId:id,scale:0.5});
      }catch(err){
        previewError=err?.message||'Figma 预览图导出失败';
      }
    }
    for(const {child,parentId,depth:d,vectorGroup,collapsedFrom} of visibleLayers(node,{pruneVectors:true,collapseWrappers:true})){
      if(index<start){index++;continue;}
      const layer=compact({...summarize(child,origin),parentId,depth:d,collapsedFrom,vectorGroup:vectorGroup?true:undefined,childCount:vectorGroup&&child.children?.length?child.children.length:undefined});
      bytes+=Buffer.byteLength(JSON.stringify(layer))+1;
      if(layers.length>=MAX_LAYERS||bytes>PAGE_BYTES){
        if(!layers.length)throw new FigmaError('Figma 图层数据过大，请使用更小的局部图层链接');
        const vectorClusterHints=detectVectorClusterHints(layers);
        return compact({file,frame,layers,vectorClusterHints,preview,previewError,truncated:true,nextCursor:key+':'+index});
      }
      layers.push(layer);
      index++;
    }
    if(start&&start>=index)throw new FigmaError('Figma 分页游标无效，请重新读取画板');
    const vectorClusterHints=detectVectorClusterHints(layers);
    return compact({file,frame,layers,vectorClusterHints,preview,previewError,truncated:false});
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
    const imageWidth=size>=24?buffer.readUInt32BE(16):undefined;
    const imageHeight=size>=24?buffer.readUInt32BE(20):undefined;
    const sourceWidth=imageWidth?Math.round(imageWidth/parsedScale):undefined;
    const sourceHeight=imageHeight?Math.round(imageHeight/parsedScale):undefined;
    const origin=compact({provider:'figma',source:'figma',resourceId:`${fileKey}:${id}`,uri:url,fileKey,nodeId:id,scale:parsedScale,sourceWidth,sourceHeight,imageWidth,imageHeight});
    const transform={scaleX:parsedScale,scaleY:parsedScale,offsetX:0,offsetY:0};
    return {fileKey,nodeId:id,scale:parsedScale,sourceWidth,sourceHeight,imageWidth,imageHeight,origin,transform,kind:'original',purpose:'reference',isReference:true,mimeType:'image/png',bytes:size,data:buffer.subarray(0,size).toString('base64')};
  }

  async function exportImage({url,nodeId,nodeIds,scale='1',saveTo='resource'}){
    const {fileKey,selection}=parseLink(url);
    const parsedScale=Math.min(4,Math.max(0.5,Number(scale)||1));
    const targetSaveTo=saveTo==='downloads'?'downloads':'resource';
    const buildEntry=(id,downloadUrl)=>{
      const origin=compact({provider:'figma',source:'figma',resourceId:`${fileKey}:${id}`,uri:url,fileKey,nodeId:id,scale:parsedScale});
      const transform={scaleX:parsedScale,scaleY:parsedScale,offsetX:0,offsetY:0};
      const filename=`figma-${fileKey.slice(0,12)}-${id.replaceAll(':','-').replaceAll(';','-').slice(0,100)}.png`;
      return {
        nodeId:id,
        downloadUrl,
        filename,
        sourceKey:`figma:${fileKey}:${id}@${parsedScale}`,
        origin,
        transform,
        purpose:'asset',
        isReference:false,
      };
    };
    if(Array.isArray(nodeIds)&&nodeIds.length>0){
      const ids=[];
      for(const rawId of nodeIds){
        const normalized=normalizeNodeId(rawId);
        if(!ids.includes(normalized))ids.push(normalized);
      }
      if(ids.length>12)throw new FigmaError('单次最多批量导出 12 个节点');
      const data=await get('/v1/images/'+fileKey,{ids:ids.join(','),format:'png',scale:String(parsedScale)});
      const items=[];
      for(const id of ids){
        const downloadUrl=data?.images?.[id];
        if(typeof downloadUrl!=='string'||!downloadUrl){
          throw new FigmaError(`Figma 无法渲染节点 ${id}，请检查节点是否存在且可见`);
        }
        items.push(buildEntry(id,downloadUrl));
      }
      return {items,saveTo:targetSaveTo,purpose:'asset',isReference:false};
    }
    const id=normalizeNodeId(nodeId??selection);
    const data=await get('/v1/images/'+fileKey,{ids:id,format:'png',scale:String(parsedScale)});
    const downloadUrl=data?.images?.[id];
    if(typeof downloadUrl!=='string'||!downloadUrl)throw new FigmaError('Figma 无法渲染该画板或图层，请检查节点是否存在且可见');
    const entry=buildEntry(id,downloadUrl);
    return {
      downloadUrl:entry.downloadUrl,
      filename:entry.filename,
      sourceKey:entry.sourceKey,
      origin:entry.origin,
      transform:entry.transform,
      saveTo:targetSaveTo,
      purpose:'asset',
      isReference:false,
    };
  }

  return {listFrames,readOutline,readFrame,renderPreview,exportImage};
}

function sameBox(a,b){
  return a&&b&&Math.abs(a.x-b.x)<=1&&Math.abs(a.y-b.y)<=1&&Math.abs(a.width-b.width)<=1&&Math.abs(a.height-b.height)<=1;
}

function isCollapsibleWrapper(node,onlyChild){
  if(!node||!onlyChild||(node.type!=='GROUP'&&node.type!=='FRAME'))return false;
  if(node.layoutMode==='HORIZONTAL'||node.layoutMode==='VERTICAL'||node.clipsContent)return false;
  if(Array.isArray(node.fills)&&node.fills.some(p=>p.visible!==false))return false;
  if(Array.isArray(node.strokes)&&node.strokes.some(p=>p.visible!==false))return false;
  if(Array.isArray(node.effects)&&node.effects.some(e=>e.visible!==false))return false;
  if(node.cornerRadius||node.rectangleCornerRadii)return false;
  if(node.opacity!==undefined&&node.opacity!==1)return false;
  if(node.blendMode&&node.blendMode!=='PASS_THROUGH'&&node.blendMode!=='NORMAL')return false;
  return GENERIC_WRAPPER_NAME.test(node.name||'')||node.name===onlyChild.name||sameBox(node.absoluteBoundingBox,onlyChild.absoluteBoundingBox);
}

function detectVectorClusterHints(layers){
  const byParent=new Map();
  for(const l of layers){
    if(!l.bounds||(!l.vectorGroup&&!VECTOR_TYPES.has(l.type)))continue;
    const list=byParent.get(l.parentId)||[];
    list.push(l);
    byParent.set(l.parentId,list);
  }
  const hints=[];
  const near=(a,b)=>a.x-12<=b.x+b.width&&b.x-12<=a.x+a.width&&a.y-12<=b.y+b.height&&b.y-12<=a.y+a.height;
  for(const [parentId,items] of byParent){
    if(items.length<3)continue;
    const visited=new Set();
    for(let i=0;i<items.length;i++){
      if(visited.has(i))continue;
      const queue=[i];visited.add(i);const cluster=[];
      while(queue.length){
        const cur=items[queue.shift()];
        cluster.push(cur);
        for(let j=0;j<items.length;j++){
          if(!visited.has(j)&&near(cur.bounds,items[j].bounds)){visited.add(j);queue.push(j);}
        }
      }
      if(cluster.length>=3){
        const minX=Math.min(...cluster.map(c=>c.bounds.x)),minY=Math.min(...cluster.map(c=>c.bounds.y));
        const maxX=Math.max(...cluster.map(c=>c.bounds.x+c.bounds.width)),maxY=Math.max(...cluster.map(c=>c.bounds.y+c.bounds.height));
        hints.push({parentId,bounds:{x:round(minX),y:round(minY),width:round(maxX-minX),height:round(maxY-minY)},memberIds:cluster.map(c=>c.id),count:cluster.length,hint:'相邻矢量碎片较多，可保留节点或按父容器/区域导出整张切图'});
      }
    }
  }
  return hints.length?hints:undefined;
}

function* visibleLayers(root,{pruneVectors=false,collapseWrappers=false}={}){
  const stack=[{parent:root,depth:1,index:0}];
  while(stack.length){
    const current=stack.at(-1);
    let child=current.parent.children?.[current.index++];
    if(!child){stack.pop();continue;}
    if(!isVisibleRenderable(child))continue;
    let collapsedFrom;
    if(collapseWrappers){
      let cursor=child;
      const ids=[];
      while(Array.isArray(cursor.children)){
        const vis=cursor.children.filter(isVisibleRenderable);
        if(vis.length!==1||!isCollapsibleWrapper(cursor,vis[0]))break;
        ids.push(cursor.id);
        cursor=vis[0];
      }
      if(ids.length){child=cursor;collapsedFrom=ids;}
    }
    const vectorGroup=pruneVectors&&isPureVectorSubtree(child);
    yield {child,parentId:current.parent.id,depth:current.depth,vectorGroup,collapsedFrom};
    if(!vectorGroup&&child.children?.length)stack.push({parent:child,depth:current.depth+1,index:0});
  }
}
