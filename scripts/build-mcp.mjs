import {build} from 'esbuild';
import {mkdir,readdir,readFile,writeFile} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';
import path from 'node:path';

export async function buildMcp(){
  const root=fileURLToPath(new URL('../',import.meta.url));
  const output=path.join(root,'dist/mcp/filesystem');
  await mkdir(output,{recursive:true});
  const sourcePackage=JSON.parse(await readFile(path.join(root,'node_modules/@modelcontextprotocol/server-filesystem/package.json'),'utf8'));
  await writeFile(path.join(output,'package.json'),JSON.stringify({name:sourcePackage.name,version:sourcePackage.version,type:'module'}));
  const result=await build({absWorkingDir:root,entryPoints:[path.join(root,'node_modules/@modelcontextprotocol/server-filesystem/dist/index.js')],outfile:path.join(output,'server.mjs'),bundle:true,platform:'node',format:'esm',target:'node24',metafile:true,banner:{js:"import {createRequire as __createRequire} from 'node:module';const require=__createRequire(import.meta.url);"},legalComments:'eof'});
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
}
if(process.argv[1]&&path.resolve(process.argv[1])===fileURLToPath(import.meta.url))await buildMcp();
