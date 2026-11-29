import { cp, mkdir } from 'node:fs/promises';
await mkdir('dist/ui', {recursive: true});
await cp('src/ui', 'dist/ui', {recursive: true});
await mkdir('dist/defaults', {recursive: true});
await cp('src/defaults', 'dist/defaults', {recursive: true,filter:file=>!/\.(?:ts|cts)$/.test(file)});
await mkdir('dist/ui/vendor', {recursive: true});
await cp('node_modules/marked/lib/marked.esm.js','dist/ui/vendor/marked.esm.js');
await cp('node_modules/dompurify/dist/purify.es.mjs','dist/ui/vendor/purify.es.mjs');
