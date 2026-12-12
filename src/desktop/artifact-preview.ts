import {open} from 'node:fs/promises';
import {StringDecoder} from 'node:string_decoder';

export const PREVIEW_MAX_BYTES=1024*1024;
export const CSV_MAX_DATA_ROWS=5000;
export const CSV_MAX_COLS=64;
export const CSV_MAX_CELLS=20_000;
export const CSV_MAX_HTML_BYTES=2*1024*1024;

function escapeHtml(value:string){
  return value.replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]||ch));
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
  const maxHtmlBytes=Math.max(4096,options.maxHtmlBytes??CSV_MAX_HTML_BYTES);

  const parsed=parseDelimitedTableDetailed(raw,delimiter,{
    maxDataRows,
    maxCols,
    dropTrailingIncompleteRow:Boolean(options.truncatedByBytes),
  });
  const header=parsed.rows[0]??[];
  const bodyRows=parsed.rows.slice(1);
  const colCount=Math.min(maxCols,Math.max(header.length,...bodyRows.map(r=>r.length),0));
  const headCells=Array.from({length:colCount},(_,i)=>`<th>${escapeHtml(header[i]??`列 ${i+1}`)}</th>`).join('');
  const title=escapeHtml(name);

  const headAndFooterBudget=1600;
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
  const truncNote=reasons.length?`（已截断：${reasons.join(' / ')}，完整文件请点击「打开」）`:'';

  return `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title><style>
*{box-sizing:border-box}body{margin:0;font:13px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;color:#1f2937;background:#f8faf9}
.bar{position:sticky;top:0;z-index:2;display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 16px;background:#fff;border-bottom:1px solid #e2e8e4}
.bar-title{display:flex;align-items:center;gap:10px;min-width:0;flex-wrap:wrap}.bar-title h1{margin:0;font-size:14px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta{font-size:12px;color:#64748b;white-space:nowrap}.filter{height:30px;width:220px;padding:0 10px;border:1px solid #d1d9d4;border-radius:6px;font-size:12px;outline:none;flex-shrink:0}
.filter:focus{border-color:#347e68}
.wrap{padding:12px 16px;overflow:auto;height:calc(100vh - 51px)}
table{border-collapse:collapse;width:100%;background:#fff;border:1px solid #e2e8e4;border-radius:8px;font-variant-numeric:tabular-nums}
th,td{padding:7px 10px;border-bottom:1px solid #edf1ee;border-right:1px solid #f1f5f2;text-align:left;max-width:360px;overflow-wrap:anywhere;vertical-align:top}
th{position:sticky;top:0;background:#f3f7f5;font-weight:600;color:#263830;border-bottom:1px solid #d7e0db;white-space:nowrap}
tr:nth-child(even) td{background:#fbfcfb}tr:hover td{background:#f0f6f3}
.empty{padding:32px;text-align:center;color:#64748b}
</style></head><body><header class="bar"><div class="bar-title"><h1>${title}</h1><span class="meta">${renderedRowChunks.length} 行 · ${colCount} 列${escapeHtml(truncNote)}</span></div><input id="q" class="filter" type="search" placeholder="筛选表格内容…"></header><main class="wrap">${colCount?`<table><thead><tr>${headCells}</tr></thead><tbody id="tb">${renderedRowChunks.join('')}</tbody></table>`:'<div class="empty">表格为空</div>'}</main><script>
const q=document.getElementById('q'),tb=document.getElementById('tb');
if(q&&tb){q.addEventListener('input',()=>{const v=q.value.trim().toLowerCase();for(const tr of tb.rows){tr.style.display=!v||tr.textContent.toLowerCase().includes(v)?'':'none';}});}
</script></body></html>`;
}

function inlineMd(text:string){
  let s=escapeHtml(text);
  s=s.replace(/`([^`]+)`/g,'<code>$1</code>');
  s=s.replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>');
  s=s.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g,'<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  return s;
}

export function renderMarkdownPreviewHTML(name:string,raw:string,truncated=false):string{
  const lines=raw.replace(/\r\n/g,'\n').split('\n');
  const out:string[]=[];
  let inCode=false,codeLines:string[]=[],inList=false;
  const closeList=()=>{if(inList){out.push('</ul>');inList=false;}};
  for(const line of lines){
    if(line.trimStart().startsWith('```')){
      closeList();
      if(!inCode){inCode=true;codeLines=[];}
      else{out.push(`<pre><code>${escapeHtml(codeLines.join('\n'))}</code></pre>`);inCode=false;}
      continue;
    }
    if(inCode){codeLines.push(line);continue;}
    const h=line.match(/^(#{1,6})\s+(.*)$/);
    if(h){closeList();const lvl=h[1].length;out.push(`<h${lvl}>${inlineMd(h[2])}</h${lvl}>`);continue;}
    const li=line.match(/^\s*[-*+]\s+(.*)$/);
    if(li){if(!inList){out.push('<ul>');inList=true;}out.push(`<li>${inlineMd(li[1])}</li>`);continue;}
    closeList();
    if(!line.trim()){out.push('');continue;}
    if(line.startsWith('> ')){out.push(`<blockquote>${inlineMd(line.slice(2))}</blockquote>`);continue;}
    out.push(`<p>${inlineMd(line)}</p>`);
  }
  closeList();
  if(inCode)out.push(`<pre><code>${escapeHtml(codeLines.join('\n'))}</code></pre>`);
  const title=escapeHtml(name);
  const truncBanner=truncated?'<p class="trunc-note">文件超过 1 MiB，仅展示前段内容，完整文件请点击「打开」。</p>':'';
  return `<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title><style>
body{margin:0;padding:28px 24px 48px;font:14px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif;color:#1f2937;background:#fafbfa}
article{max-width:860px;margin:0 auto;padding:28px 32px;background:#fff;border:1px solid #e4e9e6;border-radius:12px}
.trunc-note{margin:0 0 14px;padding:8px 12px;border-radius:6px;background:#f8faf9;border:1px solid #e2e8e4;font-size:12px;color:#64748b}
h1,h2,h3,h4{color:#17261f;margin:1.3em 0 .5em;line-height:1.35}h1{font-size:22px;margin-top:0;border-bottom:1px solid #edf1ee;padding-bottom:8px}
p{margin:.6em 0}ul{padding-left:20px}blockquote{margin:10px 0;padding:6px 12px;border-left:3px solid #347e68;background:#f4f8f6;color:#475569}
code{padding:1px 5px;border-radius:4px;background:#f1f5f3;font-family:ui-monospace,Consolas,monospace;font-size:.9em}
pre{padding:12px 14px;border-radius:8px;background:#f4f7f5;overflow:auto;border:1px solid #e4e9e6}pre code{padding:0;background:transparent}
a{color:#2a6f5b}
</style></head><body><article>${truncBanner}${out.join('\n')}</article></body></html>`;
}
