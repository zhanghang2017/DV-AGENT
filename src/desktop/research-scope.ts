import {isIP} from 'node:net';

export function researchOrigin(raw:unknown){
  if(typeof raw!=='string'||raw.length>2048)throw new Error('无效的调研网址');
  const url=new URL(raw);
  const host=url.hostname;
  if(!['http:','https:'].includes(url.protocol)||url.username||url.password||url.port||!host.includes('.')
    ||host.endsWith('.')||isIP(host)||/\.(local|localhost|internal|test|invalid|home\.arpa)$/i.test(host)){
    throw new Error('调研仅支持使用标准端口的公开网站');
  }
  return url.origin;
}

export function researchUrl(raw:unknown){
  researchOrigin(raw);
  const url=new URL(raw as string);
  url.hash='';
  return url.href;
}

export function matchesResearchSource(raw:string,sources:readonly string[]){
  const candidate=researchUrl(raw);
  return sources.some(source=>{
    const normalized=researchUrl(source);
    return normalized===researchOrigin(normalized)+'/'?
      researchOrigin(candidate)===researchOrigin(normalized):candidate===normalized;
  });
}

export function sameSiteNavigation(fromOrigin:string,targetUrl:string){
  try{
    const base=new URL(fromOrigin);
    const next=new URL(targetUrl);
    if(base.origin===next.origin)return true;
    if(!['http:','https:'].includes(base.protocol)||!['http:','https:'].includes(next.protocol))return false;
    const stripWww=(host:string)=>host.replace(/^www\./,'').toLowerCase();
    return stripWww(base.hostname)===stripWww(next.hostname);
  }catch{return false;}
}
