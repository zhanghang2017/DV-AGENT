import {spawn} from 'node:child_process';
import path from 'node:path';
import {existsSync} from 'node:fs';
const python=path.resolve('.venv/Scripts/python.exe');
if(!existsSync(python))throw new Error('Run npm run backend:setup first.');
const child=spawn(python,['-m','PyInstaller','--noconfirm','--clean','--onedir','--console','--name','dv-agent-ai',
  '--paths','packages/ai','--distpath','build/backend','--workpath','build/pyinstaller','--specpath','build/pyinstaller',
  '--hidden-import','openpyxl','--hidden-import','docx','--hidden-import','pptx','--hidden-import','pypdf','--copy-metadata','mcp','--hidden-import','win32job','--hidden-import','win32api','packages/ai/launcher.py'],{stdio:'inherit',windowsHide:true});
child.on('error',error=>{console.error(error.message);process.exitCode=1;});
child.on('exit',code=>process.exitCode=code??1);
