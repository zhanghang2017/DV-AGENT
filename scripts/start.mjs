import { spawn } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import path from 'node:path';
const require = createRequire(import.meta.url);
const directory = path.dirname(require.resolve('electron/package.json'));
const pathFile = path.join(directory,'path.txt');
if (!existsSync(pathFile) || !existsSync(path.join(directory,'dist',readFileSync(pathFile,'utf8').trim()))) {
  console.error('Electron 运行时尚未安装。在项目根目录的 PowerShell 执行：\n$env:ELECTRON_MIRROR="https://npmmirror.com/mirrors/electron/"\nnode node_modules/electron/install.js\n然后重新执行 npm start。');
  process.exit(1);
}
const electron = require('electron');
const env={...process.env};
// Some agent terminals set this for their own runtime. Electron needs GUI mode.
delete env.ELECTRON_RUN_AS_NODE;
// Normal launches must not inherit the hidden-window mode used by smoke tests.
delete env.DV_AGENT_SMOKE;
const child=spawn(electron,['.'],{env,stdio:'inherit'});
child.on('exit',code=>process.exit(code ?? 1));
child.on('error',error=>{console.error(error.message);process.exit(1);});
