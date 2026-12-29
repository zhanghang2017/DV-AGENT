import test from 'node:test';
import assert from 'node:assert/strict';
import {createFigmaReader} from '../src/defaults/skills/figma/scripts/reader.mjs';

const file='https://www.figma.com/design/ABC123/运营大屏';
const frameURL=file+'?node-id=12-34';
const box=(x,y,width,height)=>({x,y,width,height});
const title={id:'31:4',name:'标题',type:'TEXT',characters:'运营概况',absoluteBoundingBox:box(110,220,150,40),
  fills:[{type:'SOLID',color:{r:1,g:0.5,b:0}}],style:{fontFamily:'Inter',fontSize:24,fontWeight:600}};
const frame={id:'12:34',name:'运营大屏',type:'FRAME',absoluteBoundingBox:box(100,200,1920,1080),children:[
  {id:'13:1',type:'GROUP',name:'页头',absoluteBoundingBox:box(105,210,400,100),children:[title]},
  {id:'14:1',name:'隐藏图层',type:'RECTANGLE',visible:false},
]};

test('Figma reader lists top-level frames and reads selection in canvas-relative coordinates',async()=>{
  const calls=[];
  const reader=createFigmaReader({token:'test-token',fetcher:async(url,options)=>{
    calls.push(url);
    assert.equal(url.origin,'https://api.figma.com');
    assert.equal(options.method,'GET');
    assert.equal(options.redirect,'error');
    assert.equal(options.headers['X-Figma-Token'],'test-token');
    if(url.pathname.endsWith('/nodes'))return Response.json({name:'运营设计',nodes:{[url.searchParams.get('ids')]:{document:frame}}});
    return Response.json({name:'运营设计',document:{children:[{name:'首页',children:[{type:'SECTION',children:[frame]}]}]}});
  }});
  const list=await reader.listFrames({url:file});
  assert.equal(calls[0].pathname,'/v1/files/ABC123');
  assert.deepEqual(list,{file:'运营设计',frames:[{id:'12:34',name:'运营大屏',page:'首页',width:1920,height:1080,
    url:'https://www.figma.com/design/ABC123?node-id=12%3A34'}],truncated:false});
  const result=await reader.readFrame({url:frameURL});
  assert.equal(calls[1].searchParams.get('ids'),'12:34');
  assert.deepEqual(result.frame.bounds,box(0,0,1920,1080));
  assert.deepEqual(result.layers.map(layer=>[layer.id,layer.parentId,layer.depth]),[['13:1','12:34',1],['31:4','13:1',2]]);
  assert.deepEqual(result.layers[1].bounds,box(10,20,150,40));
  assert.equal(result.layers[1].text,'运营概况');
  assert.deepEqual(result.layers[1].style.fills[0].color,{hex:'#ff8000',alpha:1});
  assert.equal(result.layers[1].style.font.size,24);
  await reader.readFrame({url:frameURL,nodeId:'I31-4;12-34'});
  assert.equal(calls[2].searchParams.get('ids'),'I31:4;12:34');
  assert.equal(calls[2].pathname,'/v1/files/ABC123/nodes');
});

test('Figma reader pages all visible layers in order from one bounded snapshot',async()=>{
  const many={...frame,children:Array.from({length:200},(_,i)=>({...title,id:`31:${i}`,characters:'图'.repeat(800)}))};
  let requests=0;
  const reader=createFigmaReader({token:'test-token',fetcher:async()=>{
    requests++;
    return Response.json({nodes:{'12:34':{document:many}}});
  }});
  const result=await reader.readFrame({url:frameURL});
  assert.equal(result.truncated,true);
  assert.equal(result.layers[0].textTruncated,true);
  const ids=[];
  let page=result;
  for(let i=0;i<200;i++){
    const raw=JSON.stringify(page);
    assert.ok(Buffer.byteLength(raw)<=20000);
    ids.push(...JSON.parse(raw).layers.map(layer=>layer.id));
    if(!page.nextCursor)break;
    page=await reader.readFrame({url:frameURL,cursor:page.nextCursor});
  }
  assert.equal(page.truncated,false);
  assert.deepEqual(ids,many.children.map(layer=>layer.id));
  assert.equal(requests,1);
  await assert.rejects(reader.readFrame({url:file+'?node-id=12-35',cursor:result.nextCursor}),/游标/);
  await reader.readFrame({url:frameURL});
  await assert.rejects(reader.readFrame({url:frameURL,cursor:result.nextCursor}),/游标/);
  const oversized=createFigmaReader({token:'test-token',fetcher:async()=>new Response(' '.repeat(8*1024*1024+1))});
  await assert.rejects(oversized.readFrame({url:frameURL}),/数据过大/);
});

test('Figma reader rejects invalid links and reports API failures without exposing upstream data',async()=>{
  const noRequest=createFigmaReader({fetcher:()=>assert.fail('Unexpected request')});
  await assert.rejects(noRequest.listFrames({url:'https://figma.com.example.test/design/ABC123'}),/figma.com/);
  await assert.rejects(noRequest.readFrame({url:file}),/节点 ID/);
  await assert.rejects(noRequest.readFrame({url:frameURL,nodeId:'../../me'}),/无效/);
  await assert.rejects(noRequest.listFrames({url:file}),/填写/);
  const token='test-token-never-in-output';
  for(const [status,message] of [[401,/过期/],[403,/权限/],[404,/文件不存在/],[429,/限额/],[500,/暂时无法/]]){
    const reader=createFigmaReader({token,fetcher:async()=>new Response(token,{status})});
    await assert.rejects(reader.readFrame({url:frameURL}),error=>message.test(error.message)&&!error.message.includes(token));
  }
  const missing=createFigmaReader({token,fetcher:async()=>Response.json({nodes:{}})});
  await assert.rejects(missing.readFrame({url:frameURL}),/未找到/);
});

test('Figma image export resolves only the selected node as a 1x PNG',async()=>{
  const signed='https://assets.example.test/file?signature=fixture';
  const requests=[];
  const reader=createFigmaReader({token:'test-token',fetcher:async(url,options)=>{
    assert.equal(url.origin,'https://api.figma.com');
    assert.equal(url.pathname,'/v1/images/ABC123');
    assert.equal(options.headers['X-Figma-Token'],'test-token');
    assert.equal(url.searchParams.get('format'),'png');
    assert.equal(url.searchParams.get('scale'),'1');
    const id=url.searchParams.get('ids');
    requests.push(id);
    return Response.json({images:{[id]:id==='0:0'?null:signed}});
  }});
  assert.deepEqual(await reader.exportImage({url:frameURL}),{
    downloadUrl:signed,
    filename:'figma-ABC123-12-34.png',
    sourceKey:'figma:ABC123:12:34@1',
    origin:{provider:'figma',source:'figma',resourceId:'ABC123:12:34',uri:frameURL,fileKey:'ABC123',nodeId:'12:34',scale:1},
    transform:{scaleX:1,scaleY:1,offsetX:0,offsetY:0},
    saveTo:'resource',
    purpose:'asset',
    isReference:false,
  });
  assert.equal((await reader.exportImage({url:file,nodeId:'31:4'})).filename,'figma-ABC123-31-4.png');
  await assert.rejects(reader.exportImage({url:file,nodeId:'0:0'}),/无法渲染/);
  await assert.rejects(reader.exportImage({url:file}),/节点 ID/);
  assert.deepEqual(requests,['12:34','31:4','0:0']);
  const limited=createFigmaReader({token:'test-token',fetcher:async()=>new Response(signed,{status:429})});
  await assert.rejects(limited.exportImage({url:frameURL}),error=>/限额/.test(error.message)&&!error.message.includes(signed));
  const scaled=[];
  const scaledReader=createFigmaReader({token:'test-token',fetcher:async(url)=>{scaled.push(url.searchParams.get('scale'));return Response.json({images:{'12:34':signed}});}});
  await scaledReader.exportImage({url:frameURL,scale:2});
  assert.deepEqual(scaled,['2']);
});

test('Figma readOutline preserves visible structure, image markers and text',async()=>{
  const dashboard={
    id:'12:34',name:'大屏',type:'FRAME',absoluteBoundingBox:box(0,0,1920,1080),
    children:[
      {id:'1:1',name:'发光背景框',type:'RECTANGLE',absoluteBoundingBox:box(20,20,400,300),fills:[{type:'IMAGE',imageRef:'img1'}]},
      {id:'1:2',name:'小装饰点',type:'VECTOR',absoluteBoundingBox:box(10,10,8,8)},
      {id:'1:3',name:'零透明',type:'FRAME',opacity:0,absoluteBoundingBox:box(0,0,100,100)},
      {id:'1:4',name:'标题',type:'TEXT',characters:'实时监控',absoluteBoundingBox:box(40,30,120,32)}
    ]
  };
  let requestedDepth='';
  const reader=createFigmaReader({token:'test-token',fetcher:async(url)=>{
    requestedDepth=url.searchParams.get('depth');
    return Response.json({name:'大屏文件',nodes:{'12:34':{document:dashboard}}});
  }});
  const layout=await reader.readOutline({url:frameURL,depth:2});
  assert.equal(requestedDepth,'2');
  assert.deepEqual(layout.items.map(i=>i.id),['1:1','1:2','1:4']);
  assert.match(layout.outline,/发光背景框.*\[img\]/);
  assert.match(layout.outline,/text:"实时监控"/);
  assert.doesNotMatch(layout.outline,/零透明/);
});

test('Figma readFrame collapses pure vector subtrees and marks IMAGE fill asset candidates',async()=>{
  const moduleNode={
    id:'20:1',name:'指标模块',type:'FRAME',absoluteBoundingBox:box(100,100,400,200),
    children:[
      {id:'20:2',name:'图标组',type:'GROUP',absoluteBoundingBox:box(110,110,32,32),children:[{id:'20:3',name:'path1',type:'VECTOR',absoluteBoundingBox:box(110,110,32,32)},{id:'20:4',name:'path2',type:'LINE',absoluteBoundingBox:box(110,120,16,2)}]},
      {id:'20:5',name:'底图',type:'RECTANGLE',absoluteBoundingBox:box(100,100,400,200),fills:[{type:'IMAGE',imageRef:'bg1'}]}
    ]
  };
  const reader=createFigmaReader({token:'test-token',fetcher:async()=>Response.json({name:'M',nodes:{'20:1':{document:moduleNode}}})});
  const res=await reader.readFrame({url:file,nodeId:'20:1',depth:3});
  assert.deepEqual(res.layers.map(l=>l.id),['20:2','20:5']);
  assert.equal(res.layers[0].vectorGroup,true);
  assert.equal(res.layers[0].childCount,2);
  assert.equal(res.layers[1].assetCandidate,true);
});

test('Figma renderPreview downloads and validates PNG thumbnail bytes',async()=>{
  const pngBytes=Buffer.concat([Buffer.from([0x89,0x50,0x4e,0x47,0x0d,0x0a,0x1a,0x0a]),Buffer.from('fake-png-body')]);
  const reader=createFigmaReader({token:'test-token',fetcher:async(url)=>{
    if(url.pathname.startsWith('/v1/images/'))return Response.json({images:{'12:34':'https://assets.example.test/thumb.png'}});
    return new Response(pngBytes,{status:200,headers:{'content-type':'image/png'}});
  }});
  const preview=await reader.renderPreview({url:frameURL,scale:0.5});
  assert.equal(preview.mimeType,'image/png');
  assert.equal(preview.scale,0.5);
  assert.equal(Buffer.from(preview.data,'base64').equals(pngBytes),true);

  const badReader=createFigmaReader({token:'test-token',fetcher:async(url)=>{
    if(url.pathname.startsWith('/v1/images/'))return Response.json({images:{'12:34':'https://assets.example.test/bad.png'}});
    return new Response('not-a-png',{status:200});
  }});
  await assert.rejects(badReader.renderPreview({url:frameURL}),/PNG/);
});

test('Figma reader preserves interleaved outline and frame cursors and skips empty children truncation',async()=>{
  const many={...frame,children:Array.from({length:200},(_,i)=>({...title,id:`41:${i}`,characters:'文'.repeat(600)}))};
  const reader=createFigmaReader({token:'test-token',fetcher:async(url)=>{
    if(url.pathname==='/v1/files/ABC123')return Response.json({name:'File',document:{children:[{id:'0:1',name:'EmptyPage',type:'CANVAS'}]}});
    return Response.json({name:'File',nodes:{'12:34':{document:many}}});
  }});
  const emptyList=await reader.listFrames({url:file});
  assert.equal(emptyList.truncated,false);

  const outline1=await reader.readOutline({url:frameURL});
  assert.equal(outline1.truncated,true);
  const frame1=await reader.readFrame({url:frameURL});
  assert.equal(frame1.truncated,true);
  const outline2=await reader.readOutline({url:frameURL,cursor:outline1.nextCursor});
  assert.ok(outline2.lineCount>0);
  const frame2=await reader.readFrame({url:frameURL,cursor:frame1.nextCursor});
  assert.ok(frame2.layers.length>0);
});

test('Figma AST preprocessing collapses generic wrappers, preserves layoutMode, emits CSS/unsupportedCss and vectorClusterHints',async()=>{
  const complexFrame={
    id:'50:1',name:'核心区',type:'FRAME',absoluteBoundingBox:box(0,0,800,600),
    layoutMode:'HORIZONTAL',itemSpacing:16,paddingLeft:12,paddingRight:12,paddingTop:8,paddingBottom:8,clipsContent:true,
    children:[
      {id:'50:2',name:'Group 12',type:'GROUP',absoluteBoundingBox:box(12,8,200,80),children:[
        {id:'50:3',name:'渐变卡片',type:'FRAME',layoutMode:'VERTICAL',absoluteBoundingBox:box(12,8,200,80),
          fills:[{type:'GRADIENT_LINEAR',gradientHandlePositions:[{x:0,y:0},{x:1,y:0}],gradientStops:[{position:0,color:{r:1,g:0,b:0,a:1}},{position:1,color:{r:0,g:0,b:1,a:1}}]}],
          effects:[{type:'DROP_SHADOW',offset:{x:0,y:4},radius:12,spread:0,color:{r:0,g:0,b:0,a:0.5}},{type:'BACKGROUND_BLUR',radius:8}],
          children:[{id:'50:4',name:'数值',type:'TEXT',characters:'99.5%',absoluteBoundingBox:box(20,16,100,24)}]},
      ]},
      {id:'50:5',name:'复杂光效',type:'RECTANGLE',absoluteBoundingBox:box(240,8,100,100),blendMode:'OVERLAY',
        fills:[{type:'GRADIENT_RADIAL',gradientStops:[{position:0,color:{r:1,g:1,b:1,a:1}}]}]},
      {id:'50:6',name:'角标1',type:'VECTOR',absoluteBoundingBox:box(10,200,10,10)},
      {id:'50:7',name:'角标2',type:'VECTOR',absoluteBoundingBox:box(22,200,10,10)},
      {id:'50:8',name:'角标3',type:'LINE',absoluteBoundingBox:box(34,200,10,10)},
    ],
  };
  const reader=createFigmaReader({token:'test-token',fetcher:async()=>Response.json({name:'F',nodes:{'50:1':{document:complexFrame}}})});
  const outline=await reader.readOutline({url:file,nodeId:'50:1',depth:3});
  assert.ok(Array.isArray(outline.chunks)&&outline.chunks.length>=5);
  assert.equal(outline.chunks[0].id,'50:2');

  const res=await reader.readFrame({url:file,nodeId:'50:1',depth:4});
  assert.equal(res.frame.style.css.display,'flex');
  assert.equal(res.frame.style.css.flexDirection,'row');
  assert.equal(res.frame.style.css.overflow,'hidden');
  const card=res.layers.find(l=>l.id==='50:3');
  assert.ok(card,'layoutMode frame must not be collapsed');
  assert.deepEqual(card.collapsedFrom,['50:2']);
  assert.equal(card.parentId,'50:1');
  assert.match(card.style.css.background,/linear-gradient/);
  assert.match(card.style.css.boxShadow,/0px 4px 12px 0px/);
  assert.equal(card.style.css.backdropFilter,'blur(8px)');
  const radial=res.layers.find(l=>l.id==='50:5');
  assert.ok(radial.style.unsupportedCss.includes('fill:GRADIENT_RADIAL'));
  assert.ok(radial.style.unsupportedCss.includes('blendMode:OVERLAY'));
  assert.ok(radial.style.fills.length===1,'raw fill preserved on unsupportedCss fallback');
  assert.equal(res.vectorClusterHints?.length,1);
  assert.deepEqual(res.vectorClusterHints[0].memberIds,['50:6','50:7','50:8']);
});

test('Figma readFrame withPreview attaches image on first page only and preserves text on preview failure',async()=>{
  const pngBytes=Buffer.concat([Buffer.from([0x89,0x50,0x4e,0x47,0x0d,0x0a,0x1a,0x0a]),Buffer.from('fake-png-body')]);
  const many={...frame,children:Array.from({length:200},(_,i)=>({...title,id:`61:${i}`,characters:'文'.repeat(600)}))};
  const reader=createFigmaReader({token:'test-token',fetcher:async(url)=>{
    if(url.pathname.startsWith('/v1/images/'))return Response.json({images:{'12:34':'https://assets.example.test/thumb.png'}});
    if(url.hostname==='assets.example.test')return new Response(pngBytes,{status:200,headers:{'content-type':'image/png'}});
    return Response.json({name:'F',nodes:{'12:34':{document:many}}});
  }});
  const p1=await reader.readFrame({url:frameURL,withPreview:true});
  assert.equal(p1.truncated,true);
  assert.equal(p1.preview?.mimeType,'image/png');
  const p2=await reader.readFrame({url:frameURL,cursor:p1.nextCursor,withPreview:true});
  assert.equal(p2.preview,undefined);

  const failPreviewReader=createFigmaReader({token:'test-token',fetcher:async(url)=>{
    if(url.pathname.startsWith('/v1/images/'))return new Response('err',{status:500});
    return Response.json({name:'F',nodes:{'12:34':{document:frame}}});
  }});
  const fallback=await failPreviewReader.readFrame({url:frameURL,withPreview:true});
  assert.ok(fallback.layers.length>0);
  assert.equal(fallback.preview,undefined);
  assert.ok(typeof fallback.previewError==='string'&&fallback.previewError.length>0);
});

test('Figma pagination cursor inherits original query snapshot and rejects conflicting overrides',async()=>{
  const many={...frame,children:Array.from({length:650},(_,i)=>({...title,id:`71:${i}`,name:`item-${i}`,characters:`内容-${i}`}))};
  const reader=createFigmaReader({token:'test-token',fetcher:async()=>Response.json({name:'F',nodes:{'12:34':{document:many}}})});
  const o1=await reader.readOutline({url:frameURL,depth:4,query:'item-'});
  assert.equal(o1.truncated,true);
  // Omitting depth & query on cursor continuation automatically inherits snapshot conditions
  const o2=await reader.readOutline({url:frameURL,cursor:o1.nextCursor});
  assert.ok(o2.lineCount>0);
  // Passing a conflicting depth explicitly produces a clear conflict error
  await assert.rejects(()=>reader.readOutline({url:frameURL,depth:2,cursor:o1.nextCursor}),/参数冲突/);

  const f1=await reader.readFrame({url:frameURL,depth:2});
  assert.equal(f1.truncated,true);
  const f2=await reader.readFrame({url:frameURL,cursor:f1.nextCursor});
  assert.ok(Array.isArray(f2.layers));
  await assert.rejects(()=>reader.readFrame({url:frameURL,depth:4,cursor:f1.nextCursor}),/参数冲突/);
});

test('Figma renderPreview and exportImage return normalized origin metadata',async()=>{
  const ihdr=Buffer.alloc(24);
  Buffer.from([0x89,0x50,0x4e,0x47,0x0d,0x0a,0x1a,0x0a]).copy(ihdr,0);
  ihdr.writeUInt32BE(960,16);
  ihdr.writeUInt32BE(540,20);
  const reader=createFigmaReader({token:'test-token',fetcher:async(url)=>{
    if(url.pathname.startsWith('/v1/images/'))return Response.json({images:{'12:34':'https://assets.example.test/p.png'}});
    return new Response(ihdr,{status:200,headers:{'content-type':'image/png'}});
  }});
  const prev=await reader.renderPreview({url:frameURL,scale:0.5});
  assert.equal(prev.isReference,true);
  assert.equal(prev.origin.source,'figma');
  assert.equal(prev.origin.scale,0.5);
  assert.equal(prev.origin.imageWidth,960);
  assert.equal(prev.origin.imageHeight,540);
  assert.equal(prev.origin.sourceWidth,1920);
  assert.equal(prev.origin.sourceHeight,1080);

  const exp=await reader.exportImage({url:frameURL,scale:1});
  assert.equal(exp.purpose,'asset');
  assert.equal(exp.isReference,false);
  assert.equal(exp.saveTo,'resource');
  assert.equal(exp.sourceKey,'figma:ABC123:12:34@1');
  assert.equal(exp.origin.fileKey,'ABC123');
  assert.equal(exp.origin.nodeId,'12:34');
  assert.equal(exp.origin.scale,1);
});

test('Figma cursor rejects wrong-tool reuse with explicit tool name and retains up to 32 snapshots',async()=>{
  const makeFrame=(idx)=>({
    id:`1:${idx}`,name:`Frame ${idx}`,type:'FRAME',absoluteBoundingBox:box(0,0,1920,1080),
    children:Array.from({length:120},(_,i)=>({
      id:`${idx}:${i+10}`,name:`Layer ${'X'.repeat(40)} ${i}`,type:'TEXT',characters:`Content ${'Y'.repeat(50)} ${i}`,
      absoluteBoundingBox:box(0,i*20,200,18),
    })),
  });
  const reader=createFigmaReader({token:'test-token',fetcher:async(url)=>{
    const id=url.searchParams.get('ids');
    const idx=Number(id.split(':')[1]);
    return Response.json({name:'首页',nodes:{[id]:{document:makeFrame(idx)}}});
  }});
  const f1=await reader.readFrame({url:file,nodeId:'1:1'});
  assert.equal(f1.truncated,true);
  await assert.rejects(()=>reader.readOutline({url:file,nodeId:'1:1',cursor:f1.nextCursor}),/figma_read_frame/);
  const o1=await reader.readOutline({url:file,nodeId:'1:1'});
  assert.equal(o1.truncated,true);
  await assert.rejects(()=>reader.readFrame({url:file,nodeId:'1:1',cursor:o1.nextCursor}),/figma_outline/);
  // Create 20 additional snapshots; original f1 cursor must still survive under 32-slot LRU
  for(let k=2;k<=21;k++)await reader.readFrame({url:file,nodeId:`1:${k}`});
  const f1Next=await reader.readFrame({url:file,nodeId:'1:1',cursor:f1.nextCursor});
  assert.ok(Array.isArray(f1Next.layers)&&f1Next.layers.length>0);
});

test('Figma exportImage supports batch nodeIds in one request and explicit saveTo=downloads',async()=>{
  const calls=[];
  const reader=createFigmaReader({token:'test-token',fetcher:async(url)=>{
    calls.push({ids:url.searchParams.get('ids'),scale:url.searchParams.get('scale')});
    return Response.json({images:{
      '20:10':'https://assets.example.test/20-10.png',
      '20:11':'https://assets.example.test/20-11.png',
    }});
  }});
  const batch=await reader.exportImage({url:file,nodeIds:['20-10','20:11','20:10'],scale:2});
  assert.equal(calls.length,1);
  assert.equal(calls[0].ids,'20:10,20:11');
  assert.equal(calls[0].scale,'2');
  assert.equal(batch.saveTo,'resource');
  assert.equal(batch.purpose,'asset');
  assert.equal(batch.isReference,false);
  assert.equal(batch.items.length,2);
  assert.equal(batch.items[0].sourceKey,'figma:ABC123:20:10@2');
  assert.equal(batch.items[1].filename,'figma-ABC123-20-11.png');

  const dl=await reader.exportImage({url:file,nodeId:'20:10',scale:2,saveTo:'downloads'});
  assert.equal(dl.saveTo,'downloads');
  assert.equal(dl.purpose,'asset');
  assert.equal(dl.isReference,false);
});

test('Figma readFrame compacts 8-row module below 11KB inline budget while preserving text, colors, gradients and asset candidates',async()=>{
  const rows=Array.from({length:8},(_,i)=>({
    id:`25:${17+i}`,name:`Row ${i+1}`,type:'FRAME',layoutMode:'HORIZONTAL',itemSpacing:8,
    absoluteBoundingBox:box(20+(i>=4?250:0),613+(i%4)*34,210,32),
    fills:[{type:'GRADIENT_LINEAR',gradientHandlePositions:[{x:0,y:0},{x:1,y:0}],gradientStops:[{position:0,color:{r:0.1,g:0.3,b:0.7,a:1}},{position:1,color:{r:0.0,g:0.1,b:0.4,a:0.6}}]}],
    children:[
      {id:`30:${i}`,name:'badge',type:'RECTANGLE',absoluteBoundingBox:box(22,617,16,24),fills:[{type:'IMAGE',imageRef:`img-${i}`}]},
      {id:`31:${i}`,name:'company',type:'TEXT',characters:`企业名称${i+1}`,absoluteBoundingBox:box(44,619,100,20),fills:[{type:'SOLID',color:{r:1,g:1,b:1,a:0.7}}],style:{fontFamily:'Alibaba PuHuiTi',fontSize:14,fontWeight:400,textAlignHorizontal:'LEFT',lineHeightPx:20.123456,letterSpacing:0}},
      {id:`32:${i}`,name:'score',type:'TEXT',characters:String(95-i),absoluteBoundingBox:box(160,618,40,22),fills:[{type:'SOLID',color:{r:1,g:1,b:1,a:1}}],style:{fontFamily:'Alibaba PuHuiTi',fontSize:16,fontWeight:500,textAlignHorizontal:'RIGHT',lineHeightPx:21.953125,letterSpacing:0}},
    ],
  }));
  const card={
    id:'25:29',name:'RISE品牌竞争力',type:'FRAME',layoutMode:'VERTICAL',itemSpacing:10,
    absoluteBoundingBox:box(20,577,460,170),
    children:[
      {id:'1:159',name:'RISE品牌竞争力',type:'TEXT',characters:'RISE品牌竞争力',absoluteBoundingBox:box(20,577,460,26),fills:[{type:'SOLID',color:{r:0,g:0.843,b:1,a:1}}],style:{fontFamily:'Alibaba PuHuiTi',fontSize:20,fontWeight:500,textAlignHorizontal:'LEFT',lineHeightPx:26,letterSpacing:0.4}},
      ...rows,
    ],
  };
  const reader=createFigmaReader({token:'test-token',fetcher:async()=>Response.json({name:'首页',nodes:{'25:29':{document:card}}})});
  const res=await reader.readFrame({url:file,nodeId:'25:29'});
  const bytes=Buffer.byteLength(JSON.stringify(res));
  assert.equal(res.truncated,false,'8-row card must fit in a single page');
  assert.ok(bytes<11000,`expected compact payload < 11000 bytes, got ${bytes}`);
  const row0=res.layers.find(l=>l.id==='25:17');
  assert.match(row0.style.css.background,/linear-gradient/);
  assert.equal(row0.style.fills,undefined,'translated linear gradient should not duplicate fills stops');
  const text0=res.layers.find(l=>l.id==='31:0');
  assert.equal(text0.text,'企业名称1');
  assert.equal(text0.style.font.align,undefined,'default LEFT align omitted');
  assert.equal(text0.style.font.letterSpacing,undefined,'zero letterSpacing omitted');
  assert.equal(text0.style.font.lineHeight,20.12);
});

test('Figma listFrames distinguishes top_level_frame from partial_node and readFrame/readOutline include absoluteBounds',async()=>{
  const card={
    id:'25:29',name:'RISE品牌竞争力',type:'FRAME',
    absoluteBoundingBox:box(20,577,460,170),
    children:[{id:'1:159',name:'title',type:'TEXT',characters:'RISE品牌竞争力',absoluteBoundingBox:box(20,577,460,26)}],
  };
  const topFrame={
    id:'1:2',name:'首页',type:'FRAME',
    absoluteBoundingBox:box(0,0,1920,1080),
    children:[card],
  };
  const reader=createFigmaReader({token:'test-token',fetcher:async(url)=>{
    if(url.pathname==='/v1/files/ABC123'){
      return Response.json({name:'首页',document:{children:[{id:'0:1',name:'Page 1',type:'CANVAS',children:[topFrame]}]}});
    }
    return Response.json({name:'首页',nodes:{'25:29':{document:card}}});
  }});

  const topListed=await reader.listFrames({url:file+'?node-id=1-2&m=dev'});
  assert.equal(topListed.scope,'top_level_frame');
  assert.equal(topListed.targetNode.id,'1:2');
  assert.equal(topListed.frames.length,1);

  const partialListed=await reader.listFrames({url:file+'?node-id=25-29&m=dev'});
  assert.equal(partialListed.scope,'partial_node');
  assert.deepEqual(partialListed.frames,[]);
  assert.equal(partialListed.parentFrame.id,'1:2');
  assert.equal(partialListed.parentFrame.width,1920);
  assert.equal(partialListed.targetNode.positionHint,'middle-left');
  assert.deepEqual(partialListed.targetNode.boundsInParent,{x:20,y:577,width:460,height:170});
  assert.equal(partialListed.targetNode.id,'25:29');
  assert.deepEqual(partialListed.targetNode.absoluteBounds,{x:20,y:577,width:460,height:170});

  const outlined=await reader.readOutline({url:file+'?node-id=25-29'});
  assert.deepEqual(outlined.frame.absoluteBounds,{x:20,y:577,width:460,height:170});
  const framed=await reader.readFrame({url:file+'?node-id=25-29'});
  assert.deepEqual(framed.frame.absoluteBounds,{x:20,y:577,width:460,height:170});
});

test('portable Figma bundle works from an isolated MCP client', async t => {
  const {Client}=await import('@modelcontextprotocol/sdk/client/index.js');
  const {StdioClientTransport}=await import('@modelcontextprotocol/sdk/client/stdio.js');
  const {mkdtemp,copyFile,readFile,writeFile,rm}=await import('node:fs/promises');
  const {tmpdir}=await import('node:os');
  const {join}=await import('node:path');
  const root=await mkdtemp(join(tmpdir(),'figma-mcp-'));

  const bundle=new URL('../dist/mcp/figma/',import.meta.url);
  const instructions=await readFile(new URL('SKILL.md',bundle),'utf8');
  assert.doesNotMatch(instructions,/dv-agent|builtin-figma|browser_visual_compare|todo_update|verification_submit|__full_page__|resourceId|workflow:|command:|triggers:/i);
  await copyFile(new URL('server.mjs',bundle),join(root,'server.mjs'));
  const fixture={frame};
  await writeFile(join(root,'fixture.mjs'),`
    const {frame}=${JSON.stringify(fixture)};
    globalThis.fetch=async url=>{
      if(url.origin==='https://assets.example.test')
        return new Response(Buffer.from('89504e470d0a1a0a0000000d4948445200000001000000010804000000b51c0c020000000b4944415478da6364f80f00010501012718e3660000000049454e44ae426082','hex'),{headers:{'content-type':'image/png'}});
      if(url.origin!=='https://api.figma.com')throw new Error('Unexpected origin');
      if(url.pathname.startsWith('/v1/images/'))return Response.json({images:{'12:34':'https://assets.example.test/node.png'}});
      if(url.pathname.endsWith('/nodes'))return Response.json({name:'Design',nodes:{'12:34':{document:frame}}});
      return Response.json({name:'Design',document:{children:[{name:'Page',children:[frame]}]}});
    };
  `);
  const client=new Client({name:'portable-client',version:'1.0.0'});
  const transport=new StdioClientTransport({command:process.execPath,cwd:root,
    args:['--import','./fixture.mjs','server.mjs'],env:{FIGMA_ACCESS_TOKEN:'fixture'}});
  t.after(async()=>{await client.close();await rm(root,{recursive:true,force:true});});
  await client.connect(transport);
  const {tools}=await client.listTools();
  assert.equal(tools.length,5);
  assert.doesNotMatch(JSON.stringify(tools),/dv-agent|builtin-figma|verification_submit|resourceId|saveTo/i);
  for(const {name} of tools){
    const result=await client.callTool({name,arguments:{url:name==='figma_list_frames'?file:frameURL}});
    assert.ok(!result.isError,JSON.stringify(result.content));
    assert.doesNotMatch(JSON.stringify(result),/dv-agent|builtin-figma|verification_submit|resourceId|isReference|saveTo/i);
    if(name==='figma_render_preview')assert.ok(result.content.some(p=>p.type==='image'&&p.data));
    if(name==='figma_download_image'){
      assert.equal(JSON.parse(result.content[0].text)[0].downloadUrl,'https://assets.example.test/node.png');
      assert.equal(result.structuredContent.downloadUrl,'https://assets.example.test/node.png');
    }
  }
});
