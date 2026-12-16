import {spawn} from 'node:child_process';
import electron from 'electron';
import {mkdir,mkdtemp,rm} from 'node:fs/promises';
import path from 'node:path';
await mkdir('artifacts',{recursive:true});
const profile=await mkdtemp(path.resolve('artifacts/browser-smoke-'));
const env={...process.env,DV_AGENT_SMOKE:'1',DV_AGENT_DATA_DIR:profile,DV_AGENT_SMOKE_NODE:process.execPath,...(process.argv.includes('--credentials')?{DV_AGENT_CREDENTIAL_SMOKE_ONLY:'1'}:{}),...(process.argv.includes('--toolbar')?{DV_AGENT_TOOLBAR_SMOKE_ONLY:'1'}:{})};delete env.ELECTRON_RUN_AS_NODE;
const entry=process.argv.includes('--ask-user')?'scripts/ask-user-smoke.cjs':process.argv.includes('--eval')?'scripts/browser-eval-smoke.cjs':process.argv.includes('--browser-ui')?'scripts/browser-ui-smoke.cjs':process.argv.includes('--handoff')?'scripts/handoff-smoke.cjs':process.argv.includes('--delivery')?'scripts/delivery-smoke.cjs':process.argv.includes('--kernel')?'scripts/kernel-smoke.cjs':process.argv.includes('--screenshot')?'scripts/screenshot-smoke.cjs':process.argv.includes('--research')?'scripts/research-smoke.cjs':'scripts/electron-smoke.cjs';
const args=[entry,...process.argv.slice(2).filter(arg=>['--streaming','--timing','--compact','--images','--settings','--timeline','--history-confirmation','--slash'].includes(arg))];
const child=spawn(electron,args,{env,stdio:'inherit',windowsHide:true});
try {
  process.exitCode=await new Promise((resolve,reject)=>{child.once('exit',code=>resolve(code??1));child.once('error',reject);});
} finally {
  await rm(profile,{recursive:true,force:true,maxRetries:20,retryDelay:100});
}
