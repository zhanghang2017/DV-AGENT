class FigmaError extends Error {}

function parseLink(value){
  let url;
  try{url=new URL(value);}catch{throw new FigmaError('请输入 Figma Design 文件或画板链接');}
  const match=/^\/(?:design|file)\/([a-z\d]+)(?:\/|$)/i.exec(url.pathname);
  if(!match||!['https://www.figma.com','https://figma.com'].includes(url.origin)||url.username||url.password){
    throw new FigmaError('请输入 figma.com 上的 Figma Design 文件或画板链接');
  }
  return {fileKey:match[1],selection:url.searchParams.get('node-id'),fileUrl:url.origin+match[0].replace(/\/$/,'')};
}

function normalizeNodeId(value){
  if(typeof value!=='string')throw new FigmaError('请提供画板或图层的节点 ID');
  const id=value.trim().replace(/(\d+)-(\d+)/g,'$1:$2');
  if(!/^(?:I?\d+:\d+)(?:;\d+:\d+)*$/.test(id)||id.length>200)throw new FigmaError('无效的 Figma 节点 ID');
  return id;
}

exports.FigmaError=FigmaError;
exports.parseLink=parseLink;
exports.normalizeNodeId=normalizeNodeId;
