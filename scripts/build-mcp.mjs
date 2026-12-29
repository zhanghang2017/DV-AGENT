import {build} from 'esbuild';
import {mkdir,readdir,readFile,writeFile} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';
import path from 'node:path';

export async function buildMcp(){
  const root=fileURLToPath(new URL('../',import.meta.url));
  const filesystem=await bundle(root,'dist/mcp/filesystem','node_modules/@modelcontextprotocol/server-filesystem/dist/index.js');
  const sourcePackage=JSON.parse(await readFile(path.join(root,'node_modules/@modelcontextprotocol/server-filesystem/package.json'),'utf8'));
  await writeFile(path.join(filesystem,'package.json'),JSON.stringify({name:sourcePackage.name,version:sourcePackage.version,type:'module'}));
  const skills='src/defaults/skills';
  for(const folder of await readdir(path.join(root,skills),{withFileTypes:true})){
    if(!folder.isDirectory())continue;
    const entry=path.posix.join(skills,folder.name,'scripts/server.mjs');
    if(await readFile(path.join(root,entry)).then(()=>true,error=>{if(error.code==='ENOENT')return false;throw error;})){
      await bundle(root,path.posix.join('dist/defaults/skills',folder.name,'scripts'),entry,{hostIntegration:folder.name==='figma'});
      if(folder.name==='figma'){
        const portable=await bundle(root,'dist/mcp/figma',entry);
        const document=await readFile(path.join(root,skills,folder.name,'SKILL.md'),'utf8');
        const body=document.match(/^---\r?\n[\s\S]*?\r?\n---\r?\n([\s\S]+)$/)?.[1].trim();
        if(!body)throw new Error('Missing portable Figma skill instructions');
        await writeFile(path.join(portable,'SKILL.md'),`---
name: figma
description: Read Figma frames, inspect layouts and export PNGs.
---

${body}
`);
      }
    }
  }
}

async function bundle(root,directory,entry,{hostIntegration=false}={}){
  const output=path.join(root,directory);
  await mkdir(output,{recursive:true});
  const result=await build({
    define:{'import.meta.hostIntegration':String(hostIntegration)},
    absWorkingDir:root,entryPoints:[path.join(root,entry)],outfile:path.join(output,'server.mjs'),bundle:true,platform:'node',format:'esm',target:'node24',metafile:true,banner:{js:"import {createRequire as __createRequire} from 'node:module';const require=__createRequire(import.meta.url);"},legalComments:'eof'});
  const packages=new Set();
  for(const input of Object.keys(result.metafile.inputs)){
    let directory=path.dirname(path.resolve(root,input));
    while(directory!==root&&path.dirname(directory)!==directory){
      if(await readFile(path.join(directory,'package.json'),'utf8').then(value=>!!JSON.parse(value).name,()=>false)){packages.add(directory);break;}
      directory=path.dirname(directory);
    }
  }
  const notices=[];
  for(const directory of [...packages].sort()){
    const pkg=JSON.parse(await readFile(path.join(directory,'package.json'),'utf8'));
    if(!pkg.name)continue;
    const licenses=(await readdir(directory)).filter(name=>/^(license|licence|copying|notice)(\.|$)/i.test(name));
    notices.push(`${pkg.name} ${pkg.version}\nLicense: ${pkg.license??'See upstream license'}`);
    for(const name of licenses)notices.push(await readFile(path.join(directory,name),'utf8'));
    if(pkg.name==='@modelcontextprotocol/server-filesystem')notices.push(await readFile(path.join(root,'scripts/mcp-licenses/filesystem-LICENSE'),'utf8'));
  }
  await writeFile(path.join(output,'THIRD-PARTY-NOTICES.txt'),notices.join('\n\n----------------\n\n'));
  return output;
}
if(process.argv[1]&&path.resolve(process.argv[1])===fileURLToPath(import.meta.url))await buildMcp();
