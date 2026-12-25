import {Server} from '@modelcontextprotocol/sdk/server/index.js';
import {StdioServerTransport} from '@modelcontextprotocol/sdk/server/stdio.js';
import {CallToolRequestSchema,ListToolsRequestSchema} from '@modelcontextprotocol/sdk/types.js';
import {createFigmaReader,FigmaError} from './reader.mjs';

const descriptions=[
  {name:'figma_list_frames',description:'列出 Figma Design 文件中的页面和顶层画板。文件链接没有 node-id 时先列出候选。',
    inputSchema:{type:'object',properties:{url:{type:'string',description:'Figma Design 文件链接'}},required:['url'],additionalProperties:false}},
  {name:'figma_outline',description:'以紧凑树形大纲读取画板或模块层级结构（单次可返回数百图层），支持按名称/文本关键字（query）或坐标区域（region）过滤定位目标节点 ID。',
    inputSchema:{type:'object',properties:{url:{type:'string',description:'Figma Design 文件或画板链接'},nodeId:{type:'string',description:'节点 ID；省略时使用链接中的 node-id'},depth:{type:'integer',minimum:1,maximum:8,description:'读取深度（1-8，默认 6）'},query:{type:'string',description:'可选：按图层名称或文本内容关键字过滤'},region:{type:'object',properties:{x:{type:'number'},y:{type:'number'},width:{type:'number'},height:{type:'number'}},required:['x','y','width','height'],additionalProperties:false,description:'可选：按相对画板坐标区域过滤'},cursor:{type:'string',description:'上一页的 nextCursor，首页省略'}},required:['url'],additionalProperties:false}},
  {name:'figma_render_preview',description:'导出画板或模块的缩略图给模型进行视觉核对，用于识别跨图层叠放的业务模块边界。',
    inputSchema:{type:'object',properties:{url:{type:'string',description:'Figma Design 文件或画板链接'},nodeId:{type:'string',description:'节点 ID；省略时使用链接中的 node-id'},scale:{type:'number',minimum:0.25,maximum:2,description:'缩放比例（0.25-2，默认 0.5）'}},required:['url'],additionalProperties:false}},
  {name:'figma_read_frame',description:'读取指定画板或局部模块的布局、相对坐标、文字、样式（含 CSS 预转译与 unsupportedCss 回落）、矢量聚类建议与图片资源候选（已自动折叠冗余空容器与纯装饰矢量子树）。可选 withPreview=true 在首页同时返回局部缩略图；有 nextCursor 时用相同链接、节点和该游标读取下一页。',
    inputSchema:{type:'object',properties:{url:{type:'string',description:'Figma Design 文件或画板链接'},nodeId:{type:'string',description:'从画板或布局列表选择的节点 ID；省略时使用链接中的 node-id'},depth:{type:'integer',minimum:1,maximum:6,description:'可选：限制节点树最大深度（1-6）'},cursor:{type:'string',description:'上一页的 nextCursor，首页省略'},withPreview:{type:'boolean',description:'可选：首页同时返回该节点的局部缩略图（分页游标续读时不重复附图，失败时仍保留结构数据）'}},required:['url'],additionalProperties:false}},
  {name:'figma_download_image',description:'将指定 Figma 画板、图标或图层导出为 PNG 切图素材。多个图标/切图建议用 nodeIds 一次批量导出（最多 12 个）。默认保存到受控任务资源区（按节点与倍率幂等去重、不污染下载目录，可直接通过 resourceId 读图或上传）；用户明确要求下载到本地时传 saveTo="downloads"。',
    inputSchema:{type:'object',properties:{url:{type:'string',description:'Figma Design 文件、画板或图层链接'},nodeId:{type:'string',description:'单节点导出时的节点 ID；省略时使用链接中的 node-id'},nodeIds:{type:'array',items:{type:'string'},minItems:1,maxItems:12,description:'可选：一次批量导出的多个节点 ID（1-12 个）'},scale:{type:'number',minimum:0.5,maximum:4,description:'导出倍率（0.5-4，默认 1）'},saveTo:{type:'string',enum:['resource','downloads'],description:'保存目标：resource（默认，受控任务资源区）或 downloads（用户系统下载目录）'}},required:['url'],additionalProperties:false}},
];
const tools=descriptions.map(tool=>({...tool,annotations:{readOnlyHint:tool.name!=='figma_download_image'}}));
const reader=createFigmaReader({token:process.env.FIGMA_ACCESS_TOKEN});
const server=new Server({name:'dv-agent-figma',version:'1.0.0'},{capabilities:{tools:{}}});
server.setRequestHandler(ListToolsRequestSchema,()=>({tools}));
server.setRequestHandler(CallToolRequestSchema,async({params})=>{
  try{
    const args=params.arguments??{};
    let result;
    if(params.name==='figma_list_frames')result=await reader.listFrames(args);
    else if(params.name==='figma_outline')result=await reader.readOutline(args);
    else if(params.name==='figma_render_preview'){
      const preview=await reader.renderPreview(args);
      const {data,mimeType,...meta}=preview;
      return {content:[{type:'text',text:JSON.stringify(meta)},{type:'image',data,mimeType}]};
    }else if(params.name==='figma_read_frame'){
      const {preview,...rest}=await reader.readFrame(args);
      if(preview){
        const {data,mimeType,...meta}=preview;
        return {content:[{type:'text',text:JSON.stringify({...rest,preview:meta})},{type:'image',data,mimeType}]};
      }
      result=rest;
    }
    else if(params.name==='figma_download_image')return {content:[],structuredContent:await reader.exportImage(args)};
    else throw new FigmaError('未知 Figma 工具');
    return {content:[{type:'text',text:JSON.stringify(result)}]};
  }catch(error){
    return {isError:true,content:[{type:'text',text:error instanceof FigmaError?error.message:'读取 Figma 设计失败'}]};
  }
});
await server.connect(new StdioServerTransport());
