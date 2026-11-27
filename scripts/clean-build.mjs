import {rm} from 'node:fs/promises';
import {fileURLToPath} from 'node:url';
import path from 'node:path';
const root=fileURLToPath(new URL('../',import.meta.url));
const target=path.resolve(root,'dist');
if(path.dirname(target)!==path.resolve(root)||path.basename(target)!=='dist')throw new Error('Unexpected build output path');
await rm(target,{recursive:true,force:true,maxRetries:10,retryDelay:100});
