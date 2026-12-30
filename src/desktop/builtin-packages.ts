import {randomUUID} from 'node:crypto';
import path from 'node:path';
import {figmaPackage} from '../defaults/skills/figma/registration.js';
import type {Repository} from './repository.js';

export interface PngTransferItem {
  url:string;
  filename:string;
  origin?:Record<string,unknown>;
  transform?:Record<string,unknown>;
  sourceKey?:string;
  nodeId?:string;
  purpose?:string;
  isReference?:boolean;
}

export type PngTransferResult=
  | (PngTransferItem&{saveTo?:'resource'|'downloads'})
  | {items:PngTransferItem[];saveTo?:'resource'|'downloads'};

export interface PngToolEffect {
  defaultSaveTo?:'resource'|'downloads';
  prepare(args:Record<string,unknown>):string;
  transfer(result:unknown):PngTransferResult;
}

export interface BuiltinSkillPackage {
  id:string;
  folder:string;
  skill:{name:string;command:string;tools:readonly string[]};
  service:{
    name:string;
    provider:string;
    entry:string;
    description?:string;
    credential?:{key:string;label:string;hint?:string;normalize(value:unknown):string};
    toolClassifications?:Readonly<Record<string,'readonly'|'side_effect'>>;
    toolEffectTypes?:Readonly<Record<string,'read'|'mutation'|'artifact'|'navigation'>>;
    toolLocatorFields?:Readonly<Record<string,readonly string[]>>;
    effects?:Readonly<Record<string,PngToolEffect>>;
  };
}

export const builtinPackages:readonly BuiltinSkillPackage[]=[figmaPackage];
export const packageById=(id:string)=>builtinPackages.find(pkg=>pkg.id===id);
export const installedSkillDirectory=(profile:string,pkg:BuiltinSkillPackage)=>path.join(profile,'skills','builtin',pkg.folder);

export function builtinSkillRecords(profile:string){
  return builtinPackages.map(pkg=>({
    id:pkg.id,builtin:true,directory:installedSkillDirectory(profile,pkg),
    name:pkg.skill.name,command:pkg.skill.command,
    serviceId:pkg.id,requiresCredentials:!!pkg.service.credential,
    policy:{server:pkg.id,tools:pkg.skill.tools},
  }));
}

export function builtinServiceDetails(id:string){
  const service=packageById(id)?.service;
  return service&&{description:service.description,credentialLabel:service.credential?.label,credentialKey:service.credential?.key,credentialHint:service.credential?.hint};
}

export async function initializePackageServices(repository:Repository){
  const servers=repository.publicSettings().mcp;
  if(builtinPackages.every(pkg=>servers.some(server=>server.id===pkg.id&&server.provider===pkg.service.provider&&server.name===pkg.service.name)))return;
  await repository.editConfig(data=>{
    for(const pkg of builtinPackages){
      const {id,service}=pkg;
      const existing=data.settings.mcp.find(server=>server.id===id);
      if(existing?.provider===service.provider){existing.name=service.name;continue;}
      if(existing){
        existing.id=randomUUID();
        const oldKey='mcp:'+id;
        if(data.secrets[oldKey])data.secrets['mcp:'+existing.id]=data.secrets[oldKey];
        delete data.secrets[oldKey];
      }
      data.settings.mcp.push({id,name:service.name,type:'builtin',provider:service.provider,enabled:false});
    }
  });
}

export function packageRuntime(config:any,executable:string,resources:string,packages=builtinPackages){
  return {...config,mcp:config.mcp.map((server:any)=>{
    const {builtinToolClassifications:_c,builtinToolEffectTypes:_e,builtinToolLocatorFields:_l,builtinTrusted:_t,...sanitized}=server;
    const pkg=packages.find(pkg=>pkg.id===sanitized.id);
    if(sanitized.type!=='builtin'||!pkg||sanitized.provider!==pkg.service.provider)return sanitized;
    const {entry,credential,effects,toolClassifications,toolEffectTypes,toolLocatorFields}=pkg.service;
    const normalizedLocators=toolLocatorFields
      ?Object.fromEntries(Object.entries(toolLocatorFields).map(([toolName,fields])=>[toolName,[...fields]]))
      :undefined;
    return {
      ...sanitized,type:'stdio',command:executable,args:[path.join(resources,pkg.folder,entry)],
      runtimeEnv:{ELECTRON_RUN_AS_NODE:'1'},
      credentialKeys:credential?[credential.key]:[],
      credentialLabel:credential?.label,
      effectTools:Object.keys(effects??{}),
      builtinTrusted:true,
      ...(toolClassifications?{builtinToolClassifications:{...toolClassifications}}:{}),
      ...(toolEffectTypes?{builtinToolEffectTypes:{...toolEffectTypes}}:{}),
      ...(normalizedLocators?{builtinToolLocatorFields:normalizedLocators}:{}),
      raiseToolErrors:true,
    };
  })};
}
