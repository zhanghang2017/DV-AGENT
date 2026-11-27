import {spawnSync} from 'node:child_process';
import path from 'node:path';
const run=(command,args)=>{const result=spawnSync(command,args,{stdio:'inherit',windowsHide:true});if(result.error||result.status!==0)throw new Error('Python backend setup failed; Python 3.14 x64 is required.');};
run(process.env.DV_AGENT_PYTHON||'python',['-c','import sys,struct; assert sys.version_info[:2]==(3,14) and struct.calcsize("P")==8, "Python 3.14 x64 required"']);
run(process.env.DV_AGENT_PYTHON||'python',['-m','venv','.venv']);
run(path.resolve('.venv/Scripts/python.exe'),['-m','pip','install','-r','packages/ai/requirements.lock']);
