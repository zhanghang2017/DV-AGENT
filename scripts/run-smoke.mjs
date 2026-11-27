import {spawn} from 'node:child_process';
import electron from 'electron';
import {mkdir,mkdtemp,rm} from 'node:fs/promises';
import path from 'node:path';
await mkdir('artifacts',{recursive:true});
const profile=await mkdtemp(path.resolve('artifacts/browser-smoke-'));
const env={...process.env,DV_AGENT_SMOKE:'1',DV_AGENT_DATA_DIR:profile};delete env.ELECTRON_RUN_AS_NODE;
const child=spawn(electron,['scripts/electron-smoke.cjs'],{env,stdio:'inherit',windowsHide:true});
try {
  process.exitCode=await new Promise((resolve,reject)=>{child.once('exit',code=>resolve(code??1));child.once('error',reject);});
} finally {
  await rm(profile,{recursive:true,force:true,maxRetries:20,retryDelay:100});
}
