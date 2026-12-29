import {Server} from '@modelcontextprotocol/sdk/server/index.js';
import {StdioServerTransport} from '@modelcontextprotocol/sdk/server/stdio.js';
import {CallToolRequestSchema,ListToolsRequestSchema} from '@modelcontextprotocol/sdk/types.js';
import {createFigmaReader,FigmaError} from './reader.mjs';

// The standard stdio service exposes only portable Figma data. The desktop
// build keeps the legacy download adapter contract for existing clients.
const savePreference=import.meta.hostIntegration?{
  saveTo:{type:'string',enum:['resource','downloads'],description:'可选的客户端保存偏好'},
}:{};

function previewContent({data,mimeType,...metadata},frame){
  if(!import.meta.hostIntegration){
    delete metadata.purpose;
    delete metadata.isReference;
    if(metadata.origin)delete metadata.origin.resourceId;
  }
  const info=frame?{...frame,preview:metadata}:metadata;
  return {content:[{type:'text',text:JSON.stringify(info)},{type:'image',data,mimeType}]};
}

const descriptions=[
  {name:'figma_list_frames',description:'列出 Figma Design 文件中的页面和顶层画板。文件链接没有 node-id 时先列出候选。',
    inputSchema:{type:'object',properties:{url:{type:'string',description:'Figma Design 文件链接'}},required:['url'],additionalProperties:false}},
  {name:'figma_outline',description:'以紧凑树形大纲读取画板或模块层级结构（单次可返回数百图层），支持按名称/文本关键字（query）或坐标区域（region）过滤定位目标节点 ID。',
    inputSchema:{type:'object',properties:{url:{type:'string',description:'Figma Design 文件或画板链接'},nodeId:{type:'string',description:'节点 ID；省略时使用链接中的 node-id'},depth:{type:'integer',minimum:1,maximum:8,description:'读取深度（1-8，默认 6）'},query:{type:'string',description:'可选：按图层名称或文本内容关键字过滤'},region:{type:'object',properties:{x:{type:'number'},y:{type:'number'},width:{type:'number'},height:{type:'number'}},required:['x','y','width','height'],additionalProperties:false,description:'可选：按相对画板坐标区域过滤'},cursor:{type:'string',description:'上一页的 nextCursor，首页省略'}},required:['url'],additionalProperties:false}},
  {name:'figma_render_preview',description:'导出画板或模块的缩略图给模型进行视觉核对，用于识别跨图层叠放的业务模块边界。',
    inputSchema:{type:'object',properties:{url:{type:'string',description:'Figma Design 文件或画板链接'},nodeId:{type:'string',description:'节点 ID；省略时使用链接中的 node-id'},scale:{type:'number',minimum:0.25,maximum:2,description:'缩放比例（0.25-2，默认 0.5）'}},required:['url'],additionalProperties:false}},
  {name:'figma_read_frame',description:'读取指定画板或局部模块的布局、相对坐标、文字、样式（含 CSS 预转译与 unsupportedCss 回落）、矢量聚类建议与图片资源候选（已自动折叠冗余空容器与纯装饰矢量子树）。可选 withPreview=true 在首页同时返回局部缩略图；有 nextCursor 时用相同链接、节点和该游标读取下一页。',
    inputSchema:{type:'object',properties:{url:{type:'string',description:'Figma Design 文件或画板链接'},nodeId:{type:'string',description:'从画板或布局列表选择的节点 ID；省略时使用链接中的 node-id'},depth:{type:'integer',minimum:1,maximum:6,description:'可选：限制节点树最大深度（1-6）'},cursor:{type:'string',description:'上一页的 nextCursor，首页省略'},withPreview:{type:'boolean',description:'可选：首页同时返回该节点的局部缩略图（分页游标续读时不重复附图，失败时仍保留结构数据）'}},required:['url'],additionalProperties:false}},
  {name:'figma_download_image',description:'将指定 Figma 画板、图标或图层导出为 PNG 切图素材。多个图标/切图建议用 nodeIds 一次批量导出（最多 12 个）。返回临时 PNG 下载链接和文件名，保存位置由客户端决定。',
    inputSchema:{type:'object',properties:{url:{type:'string',description:'Figma Design 文件、画板或图层链接'},nodeId:{type:'string',description:'单节点导出时的节点 ID；省略时使用链接中的 node-id'},nodeIds:{type:'array',items:{type:'string'},minItems:1,maxItems:12,description:'可选：一次批量导出的多个节点 ID（1-12 个）'},scale:{type:'number',minimum:0.5,maximum:4,description:'导出倍率（0.5-4，默认 1）'},...savePreference},required:['url'],additionalProperties:false}},
];
const tools=descriptions.map(tool=>({...tool,annotations:{readOnlyHint:tool.name!=='figma_download_image'}}));
const reader=createFigmaReader({token:process.env.FIGMA_ACCESS_TOKEN});
const server=new Server({name:'figma-design-reader',version:'1.0.0'},{capabilities:{tools:{}}});
server.setRequestHandler(ListToolsRequestSchema,()=>({tools}));
server.setRequestHandler(CallToolRequestSchema,async({params})=>{
  try{
    const args=params.arguments??{};
    if(!import.meta.hostIntegration && 'saveTo' in args)throw new FigmaError('请在客户端选择保存位置');
    let result;
    if(params.name==='figma_list_frames')result=await reader.listFrames(args);
    else if(params.name==='figma_outline')result=await reader.readOutline(args);
    else if(params.name==='figma_render_preview')return previewContent(await reader.renderPreview(args));
    else if(params.name==='figma_read_frame'){
      const {preview,...frame}=await reader.readFrame(args);
      if(preview)return previewContent(preview,frame);
      result=frame;
    }
    else if(params.name==='figma_download_image'){
      const structuredContent=await reader.exportImage(args);
      if(import.meta.hostIntegration)return {content:[],structuredContent};
      const links=(structuredContent.items??[structuredContent]).map(({nodeId,filename,downloadUrl})=>({nodeId,filename,downloadUrl}));
      return {content:[{type:'text',text:JSON.stringify(links)}],
        structuredContent:structuredContent.items?{items:links}:links[0]};
    }
    else throw new FigmaError('未知 Figma 工具');
    return {content:[{type:'text',text:JSON.stringify(result)}]};
  }catch(error){
    return {isError:true,content:[{type:'text',text:error instanceof FigmaError?error.message:'读取 Figma 设计失败'}]};
  }
});
await server.connect(new StdioServerTransport());
