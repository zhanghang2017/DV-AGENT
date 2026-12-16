import {open} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {StringDecoder} from 'node:string_decoder';
import {Marked} from 'marked';
import sanitizeHtml from 'sanitize-html';

export const PREVIEW_MAX_BYTES=1024*1024;
export const CSV_MAX_DATA_ROWS=5000;
export const CSV_MAX_COLS=64;
export const CSV_MAX_CELLS=20_000;
export const CSV_MAX_HTML_BYTES=2*1024*1024;

function escapeHtml(value:string){
  return value.replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]||ch));
}

function escapeHtmlToBudget(value:string,bytes:number){
  if(bytes<=0)return '';
  let end=0;
  let high=value.length;
  while(end<high){
    const middle=Math.ceil((end+high)/2);
    if(Buffer.byteLength(escapeHtml(value.slice(0,middle)))<=bytes)end=middle;
    else high=middle-1;
  }
  if(end&&end<value.length&&/[\uD800-\uDBFF]/.test(value[end-1]))end--;
  return escapeHtml(value.slice(0,end));
}

export async function readBoundedUtf8(filePath:string,maxBytes=PREVIEW_MAX_BYTES):Promise<{text:string;truncated:boolean}>{
  const fh=await open(filePath,'r');
  try{
    const st=await fh.stat();
    const toRead=Math.min(st.size,maxBytes);
    const buf=Buffer.allocUnsafe(toRead);
    let offset=0;
    while(offset<toRead){
      const {bytesRead}=await fh.read(buf,offset,toRead-offset,offset);
      if(bytesRead<=0)break;
      offset+=bytesRead;
    }
    const slice=offset===buf.length?buf:buf.subarray(0,offset);
    const decoder=new StringDecoder('utf8');
    const text=decoder.write(slice)+(st.size>maxBytes?'':decoder.end());
    return {text,truncated:st.size>maxBytes};
  }finally{
    await fh.close();
  }
}

export interface ParseDelimitedOptions{
  maxDataRows?:number;
  maxCols?:number;
  dropTrailingIncompleteRow?:boolean;
}

export interface ParsedDelimitedResult{
  rows:string[][];
  truncatedRows:boolean;
  truncatedCols:boolean;
}

export function parseDelimitedTableDetailed(
  raw:string,
  delimiter:','|'\t'=',',
  options:ParseDelimitedOptions={},
):ParsedDelimitedResult{
  const maxDataRows=Math.max(1,options.maxDataRows??CSV_MAX_DATA_ROWS);
  const maxCols=Math.max(1,options.maxCols??CSV_MAX_COLS);
  const maxTotalRows=maxDataRows+1;
  const text=raw.replace(/^\uFEFF/,'');
  const rows:string[][]=[];
  let row:string[]=[],field='',inQuotes=false;
  let truncatedRows=false,truncatedCols=false;

  const pushField=()=>{
    if(row.length<maxCols)row.push(field);
    else truncatedCols=true;
    field='';
  };

  for(let i=0;i<text.length;i++){
    const ch=text[i];
    if(inQuotes){
      if(ch==='"'){
        if(text[i+1]==='"'){field+='"';i++;}
        else inQuotes=false;
      }else{
        field+=ch;
      }
      continue;
    }
    if(ch==='"'){inQuotes=true;continue;}
    if(ch===delimiter){pushField();continue;}
    if(ch==='\r'||ch==='\n'){
      if(ch==='\r'&&text[i+1]==='\n')i++;
      pushField();
      if(row.length>1||row[0]!==''){
        if(rows.length>=maxTotalRows){truncatedRows=true;row=[];break;}
        rows.push(row);
      }
      row=[];
      continue;
    }
    field+=ch;
  }

  if(!truncatedRows&&(field!==''||row.length||inQuotes)){
    if(options.dropTrailingIncompleteRow){
      truncatedRows=true;
    }else if(!inQuotes||field!==''||row.length){
      pushField();
      if(row.length>1||row[0]!==''){
        if(rows.length>=maxTotalRows)truncatedRows=true;
        else rows.push(row);
      }
    }
  }
  return {rows,truncatedRows,truncatedCols};
}

export function parseDelimitedTable(raw:string,delimiter:','|'\t'=',',options:ParseDelimitedOptions={}):string[][]{
  return parseDelimitedTableDetailed(raw,delimiter,options).rows;
}

export interface CsvPreviewOptions{
  truncatedByBytes?:boolean;
  maxDataRows?:number;
  maxCols?:number;
  maxCells?:number;
  maxHtmlBytes?:number;
}

export function renderCsvPreviewHTML(
  name:string,
  raw:string,
  delimiter:','|'\t'=',',
  options:CsvPreviewOptions={},
):string{
  const maxDataRows=Math.max(1,options.maxDataRows??CSV_MAX_DATA_ROWS);
  const maxCols=Math.max(1,options.maxCols??CSV_MAX_COLS);
  const maxCells=Math.max(1,options.maxCells??CSV_MAX_CELLS);
  const maxHtmlBytes=Math.max(8192,options.maxHtmlBytes??CSV_MAX_HTML_BYTES);

  const parsed=parseDelimitedTableDetailed(raw,delimiter,{
    maxDataRows,
    maxCols,
    dropTrailingIncompleteRow:Boolean(options.truncatedByBytes),
  });
  const header=parsed.rows[0]??[];
  const bodyRows=parsed.rows.slice(1);
  const colCount=Math.min(maxCols,Math.max(header.length,...bodyRows.map(r=>r.length),0));
  const title=escapeHtmlToBudget(name,480);
  const rawBytesBudget=Math.floor((maxHtmlBytes-6000)/2);
  const rawEscaped=escapeHtmlToBudget(raw,rawBytesBudget);
  const headCellBudget=Math.max(8,Math.floor((maxHtmlBytes-6000-Buffer.byteLength(rawEscaped))/Math.max(1,colCount)/2));
  const headCells=Array.from({length:colCount},(_,i)=>`<th>${escapeHtmlToBudget(header[i]??`列 ${i+1}`,headCellBudget)}</th>`).join('');

  const headAndFooterBudget=6000+Buffer.byteLength(rawEscaped);
  let htmlBytes=headAndFooterBudget+Buffer.byteLength(headCells,'utf8');
  let renderedCells=colCount;
  const renderedRowChunks:string[]=[];
  let truncatedByCells=false,truncatedByHtml=false;

  for(const r of bodyRows){
    if(renderedCells+colCount>maxCells){truncatedByCells=true;break;}
    const tr=`<tr>${Array.from({length:colCount},(_,i)=>`<td>${escapeHtml(r[i]??'')}</td>`).join('')}</tr>`;
    const trBytes=Buffer.byteLength(tr,'utf8');
    if(htmlBytes+trBytes>maxHtmlBytes){truncatedByHtml=true;break;}
    renderedRowChunks.push(tr);
    renderedCells+=colCount;
    htmlBytes+=trBytes;
  }

  const reasons:string[]=[];
  if(options.truncatedByBytes)reasons.push('超过 1 MiB');
  if(parsed.truncatedRows)reasons.push(`超过 ${maxDataRows} 行`);
  if(parsed.truncatedCols)reasons.push(`超过 ${maxCols} 列`);
  if(truncatedByCells)reasons.push(`超过 ${maxCells} 单元格`);
  if(truncatedByHtml)reasons.push('超过 2 MiB HTML 上限');
  if(rawEscaped.length<escapeHtml(raw).length)reasons.push('源码预览已截断');
  const truncNote=reasons.length?`（已截断：${reasons.join(' / ')}，完整文件请点击「打开」）`:'';

  const html=`<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title><style>
*{box-sizing:border-box}body{margin:0;font:13px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;color:#1f2937;background:#f8faf9}
.bar{position:sticky;top:0;z-index:2;display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 16px;background:#fff;border-bottom:1px solid #e2e8e4}
.bar-title{display:flex;align-items:center;gap:10px;min-width:0;flex-wrap:wrap}.bar-title h1{margin:0;font-size:14px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta{font-size:12px;color:#64748b;white-space:nowrap}.bar-actions{display:flex;align-items:center;gap:8px;flex-shrink:0}
.seg{display:inline-flex;border:1px solid #d1d9d4;border-radius:6px;overflow:hidden;background:#f8faf9}
.seg button{border:0;background:transparent;padding:4px 10px;font-size:12px;color:#475569;cursor:pointer}
.seg button.active{background:#fff;color:#17261f;font-weight:600;box-shadow:0 1px 2px rgba(0,0,0,.05)}
.filter{height:30px;width:220px;padding:0 10px;border:1px solid #d1d9d4;border-radius:6px;font-size:12px;outline:none;flex-shrink:0}
.filter:focus{border-color:#347e68}
.workspace{display:flex;height:calc(100vh - 51px)}
.raw-pane{display:none;width:42%;min-width:260px;margin:0;padding:12px 16px;overflow:auto;background:#fcfdfc;border-right:1px solid #e2e8e4;font:12px/1.6 ui-monospace,Consolas,monospace;color:#334155;white-space:pre-wrap;overflow-wrap:anywhere}
.wrap{flex:1;min-width:0;padding:12px 16px;overflow:auto;height:100%}
.workspace.split .raw-pane{display:block}
table{border-collapse:collapse;width:100%;background:#fff;border:1px solid #e2e8e4;border-radius:8px;font-variant-numeric:tabular-nums}
th,td{padding:7px 10px;border-bottom:1px solid #edf1ee;border-right:1px solid #f1f5f2;text-align:left;max-width:360px;overflow-wrap:anywhere;vertical-align:top}
th{position:sticky;top:0;background:#f3f7f5;font-weight:600;color:#263830;border-bottom:1px solid #d7e0db;white-space:nowrap}
tr:nth-child(even) td{background:#fbfcfb}tr:hover td{background:#f0f6f3}
.empty{padding:32px;text-align:center;color:#64748b}
</style></head><body><header class="bar"><div class="bar-title"><h1>${title}</h1><span class="meta">${renderedRowChunks.length} 行 · ${colCount} 列${escapeHtml(truncNote)}</span></div><div class="bar-actions"><div class="seg" role="group" aria-label="视图模式"><button type="button" id="m-table" class="active">表格</button><button type="button" id="m-split">分屏</button></div><input id="q" class="filter" type="search" placeholder="筛选表格内容…"></div></header><div id="ws" class="workspace"><pre class="raw-pane">${rawEscaped}</pre><main class="wrap">${colCount?`<table><thead><tr>${headCells}</tr></thead><tbody id="tb">${renderedRowChunks.join('')}</tbody></table>`:'<div class="empty">表格为空</div>'}</main></div><script>
const q=document.getElementById('q'),tb=document.getElementById('tb'),ws=document.getElementById('ws'),mt=document.getElementById('m-table'),ms=document.getElementById('m-split');
if(q&&tb){q.addEventListener('input',()=>{const v=q.value.trim().toLowerCase();for(const tr of tb.rows){tr.style.display=!v||tr.textContent.toLowerCase().includes(v)?'':'none';}});}
if(ws&&mt&&ms){mt.addEventListener('click',()=>{ws.classList.remove('split');mt.classList.add('active');ms.classList.remove('active');});ms.addEventListener('click',()=>{ws.classList.add('split');ms.classList.add('active');mt.classList.remove('active');});}
</script></body></html>`;
  const script=html.slice(html.lastIndexOf('<script>')+8,html.lastIndexOf('</script>'));
  const hash=createHash('sha256').update(script).digest('base64');
  return html.replace('<meta charset="utf-8">',`<meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'sha256-${hash}'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">`);
}

// Keep preview configuration isolated from the chat renderer and other callers.
const previewMarkdown=new Marked({gfm:true,breaks:true,async:false,renderer:{
  checkbox:({checked})=>`<span aria-label="${checked?'已完成':'未完成'}">${checked?'☑':'☐'}</span> `,
  image:({text})=>escapeHtml(text),
}});

function sanitizeMarkdown(html:string):string{
  return sanitizeHtml(html,{
    allowedTags:[
      'p','br','hr','h1','h2','h3','h4','h5','h6','strong','b','em','i','s','del','u',
      'sub','sup','ul','ol','li','blockquote','pre','code','a','div','span',
      'table','caption','colgroup','col','thead','tbody','tfoot','tr','th','td','details','summary',
    ],
    allowedAttributes:{
      '*':['id','title','style'],
      a:['href','target','rel'],span:['aria-label'],ol:['start','reversed'],li:['value'],
      th:['colspan','rowspan','scope','align'],td:['colspan','rowspan','align'],
      col:['span'],colgroup:['span'],details:['open'],
    },
    allowedStyles:{'*':{
      'text-align':[/^(?:left|center|right|justify)$/],
      'font-weight':[/^(?:normal|bold|[1-9]00)$/],
      'font-style':[/^(?:normal|italic|oblique)$/],
      'text-decoration':[/^(?:none|underline|line-through)$/],
    }},
    allowedSchemes:['http','https'],allowProtocolRelative:false,
    transformTags:{a:(_tag,attributes)=>{
      const {href='',title,id,style}=attributes;
      let safeHref=href.startsWith('#');
      if(/^https?:\/\//i.test(href)){
        try{safeHref=['http:','https:'].includes(new URL(href).protocol);}catch{/* Drop invalid URLs. */}
      }
      return {tagName:'a',attribs:{
        ...(title?{title}:{}),...(id?{id}:{}),...(style?{style}:{}),
        ...(safeHref?{href,...(href.startsWith('#')?{}:{target:'_blank',rel:'noopener noreferrer'})}:{}),
      }};
    }},
  });
}

export function renderMarkdownPreviewHTML(name:string,raw:string,truncated=false):string{
  const normalizedRaw=raw.replace(/^\uFEFF/,'');
  const content=sanitizeMarkdown(previewMarkdown.parse(normalizedRaw) as string);
  const title=escapeHtml(name);
  const rawEscaped=escapeHtml(normalizedRaw);
  const truncBanner=truncated?'<p class="trunc-note">文件超过 1 MiB，仅展示前段内容，完整文件请点击「打开」。</p>':'';
  return `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title><style>
*{box-sizing:border-box}body{margin:0;font:14px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;color:#1f2937;background:#fafbfa}
.mode-radio{position:absolute;opacity:0;pointer-events:none}
.topbar{position:sticky;top:0;z-index:2;display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 20px;background:#fff;border-bottom:1px solid #e4e9e6}
.topbar-title{margin:0;font-size:14px;font-weight:600;color:#17261f;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mode-tabs{display:inline-flex;border:1px solid #d1d9d4;border-radius:6px;overflow:hidden;background:#f8faf9;flex-shrink:0}
.mode-tabs label{padding:4px 10px;font-size:12px;color:#475569;cursor:pointer;user-select:none}
#v-preview:checked ~ .topbar label[for="v-preview"],#v-split:checked ~ .topbar label[for="v-split"],#v-source:checked ~ .topbar label[for="v-source"]{background:#fff;color:#17261f;font-weight:600;box-shadow:0 1px 2px rgba(0,0,0,.05)}
.workspace{padding:24px 24px 48px}
.raw-pane{display:none;margin:0;padding:20px 24px;background:#fff;border:1px solid #e4e9e6;border-radius:12px;font:13px/1.65 ui-monospace,Consolas,monospace;color:#334155;white-space:pre-wrap;overflow-wrap:anywhere}
article{max-width:926px;min-width:0;margin:0 auto;padding:28px 32px;background:#fff;border:1px solid #e4e9e6;border-radius:12px;overflow-wrap:anywhere}
#v-split:checked ~ .workspace{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;align-items:start;padding:16px 20px 32px}
#v-split:checked ~ .workspace .raw-pane{display:block;max-height:calc(100vh - 84px);overflow:auto}
#v-split:checked ~ .workspace article{max-width:none;width:100%;max-height:calc(100vh - 84px);overflow:auto}
#v-source:checked ~ .workspace .raw-pane{display:block;max-width:926px;margin:0 auto}
#v-source:checked ~ .workspace article{display:none}
.trunc-note{margin:0 0 14px;padding:8px 12px;border-radius:6px;background:#f8faf9;border:1px solid #e2e8e4;font-size:12px;color:#64748b}
h1,h2,h3,h4,h5,h6{color:#17261f;margin:1.3em 0 .5em;line-height:1.35}h1{font-size:22px;margin-top:0;border-bottom:1px solid #edf1ee;padding-bottom:8px}
p{margin:.6em 0}ul,ol{padding-left:24px}li>p{margin:.3em 0}blockquote{margin:10px 0;padding:6px 12px;border-left:3px solid #347e68;background:#f4f8f6;color:#475569}
hr{border:0;border-top:1px solid #e4e9e6;margin:24px 0}
table{display:block;width:max-content;max-width:100%;overflow-x:auto;border-collapse:collapse;margin:16px 0;overflow-wrap:normal}
th,td{border:1px solid #dce5df;padding:8px 12px;vertical-align:top;min-width:120px}th{background:#f1f5f3;font-weight:600}tbody tr:nth-child(even){background:#f8faf9}
details{margin:12px 0}summary{cursor:pointer;font-weight:600}
code{padding:1px 5px;border-radius:4px;background:#f1f5f3;font-family:ui-monospace,Consolas,monospace;font-size:.9em}
pre{padding:12px 14px;border-radius:8px;background:#f4f7f5;overflow:auto;border:1px solid #e4e9e6}pre code{padding:0;background:transparent}
a{color:#2a6f5b}
@media(max-width:760px){.workspace{padding:12px 8px 24px}#v-split:checked ~ .workspace{grid-template-columns:1fr}#v-split:checked ~ .workspace .raw-pane,#v-split:checked ~ .workspace article{max-height:none}article{padding:16px 12px}th,td{padding:6px 8px}}
</style></head><body><input class="mode-radio" type="radio" name="view" id="v-preview" checked><input class="mode-radio" type="radio" name="view" id="v-split"><input class="mode-radio" type="radio" name="view" id="v-source"><header class="topbar"><h1 class="topbar-title">${title}</h1><div class="mode-tabs" role="group" aria-label="视图模式"><label for="v-preview">预览</label><label for="v-split">分屏</label><label for="v-source">源码</label></div></header><div class="workspace"><pre class="raw-pane">${rawEscaped}</pre><article>${truncBanner}${content}</article></div></body></html>`;
}
