import {spawn} from 'node:child_process';
import {mkdtemp,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import electron from 'electron';

const directory=await mkdtemp(path.join(tmpdir(),'dv-filesystem-desktop-'));
const env={...process.env,DV_AGENT_DATA_DIR:directory,DV_AGENT_SMOKE:'1'};delete env.ELECTRON_RUN_AS_NODE;
try{
  for(const phase of ['configure','restore']){
    const child=spawn(electron,['scripts/filesystem-smoke.cjs',phase],{env,stdio:'inherit',windowsHide:true});
    const code=await new Promise((resolve,reject)=>{child.once('error',reject);child.once('exit',resolve);});
    if(code!==0)throw new Error(`Filesystem desktop ${phase} failed (${code})`);
  }
}finally{await rm(directory,{recursive:true,force:true,maxRetries:10,retryDelay:100});}
