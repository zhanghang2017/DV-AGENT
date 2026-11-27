import {spawn} from 'node:child_process';
import path from 'node:path';
const child=spawn(path.resolve('.venv/Scripts/python.exe'),['-m','unittest','discover','-s','packages/ai/tests','-v'],{env:{...process.env,PYTHONPATH:path.resolve('packages/ai'),PYTHONIOENCODING:'utf-8'},stdio:'inherit',windowsHide:true});
child.on('error',error=>{console.error(error.message);process.exitCode=1;});child.on('exit',code=>process.exitCode=code??1);
