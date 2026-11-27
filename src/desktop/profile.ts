import {existsSync} from 'node:fs';
import path from 'node:path';

export function dataDirectory(appPath: string, executable: string, packaged: boolean) {
  if (!packaged) return path.join(appPath, 'data');
  // Development builds and the unpacked release share the project's profile.
  let directory = path.dirname(executable);
  while (true) {
    if (existsSync(path.join(directory, 'src/desktop/main.ts')) && existsSync(path.join(directory, 'package.json'))) return path.join(directory, 'data');
    const parent = path.dirname(directory);
    if (parent === directory) break;
    directory = parent;
  }
  return path.join(path.dirname(executable), 'data');
}
