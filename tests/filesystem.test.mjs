import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,mkdir,cp,writeFile,readFile,rm,symlink} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import electron from 'electron';
import {Client} from '@modelcontextprotocol/sdk/client/index.js';
import {StdioClientTransport} from '@modelcontextprotocol/sdk/client/stdio.js';
import {Repository} from '../dist/desktop/repository.js';
import {DesktopApplication} from '../dist/desktop/application.js';
import {FILESYSTEM_ID,filesystemDirectory,filesystemRuntime,initializeFilesystem} from '../dist/desktop/filesystem.js';

async function fixture(t,close=async()=>{}){
  const root=await mkdtemp(path.join(tmpdir(),'dv-filesystem-'));
  t.after(async()=>{await close();await rm(root,{recursive:true,force:true,maxRetries:5,retryDelay:100});});
  return root;
}
test('built-in configuration is unique, persisted, protected, and resolves only at runtime',async t=>{
  let repo;
  const root=await fixture(t,()=>repo?.close()),prepare=c=>filesystemRuntime(c,electron,path.resolve('dist/mcp/filesystem'));
  repo=new Repository(root,{encrypt:async()=>{throw Error('Unexpected credential');},decrypt:async()=>{throw Error('Unexpected credential');}},prepare);
  await repo.load();
  await initializeFilesystem(repo);await initializeFilesystem(repo);
  const server=repo.publicSettings().mcp[0];
  assert.equal(server.id,FILESYSTEM_ID);assert.equal(server.enabled,false);assert.equal(server.type,'builtin');
  assert.equal(repo.publicSettings().mcp.length,1);assert.equal(server.command,undefined);
  const runtime=repo.runtimeConfig().mcp[0];assert.equal(runtime.type,'stdio');assert.equal(runtime.runtimeEnv.ELECTRON_RUN_AS_NODE,'1');
  assert.deepEqual(runtime.args.slice(-3),['--confine-roots','--',server.directory]);
  const revoked=[],backend={status:'stopped',state:{},request:async()=>true};
  const app=new DesktopApplication(repo,backend,()=>{},()=>{},id=>revoked.push(id));
  await assert.rejects(app.request('mcp.remove',{id:FILESYSTEM_ID}),/停用/);
  await assert.rejects(app.request('mcp.save',{value:{id:FILESYSTEM_ID,name:'escape',type:'stdio',command:'cmd',enabled:true,args:[]}}),/内置/);
  await assert.rejects(app.request('mcp.save',{value:{...server,directory:path.join(root,'missing')}}),/不存在/);
  await assert.rejects(filesystemDirectory('relative'),/有效/);
  const other=path.join(root,'other');await mkdir(other);
  await app.request('mcp.save',{value:{...server,directory:other,enabled:true}});
  assert.deepEqual(revoked,[FILESYSTEM_ID]);
  await repo.close();repo=new Repository(root,{encrypt:async v=>v,decrypt:async v=>v},prepare);await repo.load();await initializeFilesystem(repo);
  assert.equal(repo.publicSettings().mcp.length,1);assert.equal(repo.publicSettings().mcp[0].enabled,true);
  assert.equal(repo.publicSettings().mcp[0].directory,await filesystemDirectory(other));
  const reopened=new DesktopApplication(repo,backend,()=>{},()=>{});
  await rm(other,{recursive:true});await assert.rejects(reopened.request('mcp.toggle',{id:FILESYSTEM_ID,enabled:true}),/不存在/);
});

test('standalone bundled official service reads/writes offline and rejects traversal and junction escapes',async t=>{
  let client;
  const root=await fixture(t,()=>client?.close()),bundle=path.join(root,'service'),workspace=path.join(root,'工作目录 with spaces'),outside=path.join(root,'outside');
  await cp('dist/mcp/filesystem',bundle,{recursive:true});await mkdir(workspace);await mkdir(outside);
  await writeFile(path.join(outside,'private.txt'),'outside secret');
  await symlink(outside,path.join(workspace,'escape'),process.platform==='win32'?'junction':'dir');
  const transport=new StdioClientTransport({command:electron,args:[path.join(bundle,'server.mjs'),'--confine-roots','--',workspace],cwd:root,env:{ELECTRON_RUN_AS_NODE:'1',SystemRoot:process.env.SystemRoot??'',PATH:''},stderr:'pipe'});
  client=new Client({name:'dv-filesystem-test',version:'1.0.0'});await client.connect(transport);
  const tools=(await client.listTools()).tools;assert.ok(tools.some(t=>t.name==='write_file'));
  const call=async(name,args)=>client.callTool({name,arguments:args});
  assert.equal((await call('write_file',{path:path.join(workspace,'report.md'),content:'Browser report'})).isError,undefined);
  assert.equal(await readFile(path.join(workspace,'report.md'),'utf8'),'Browser report');
  assert.match(JSON.stringify(await call('read_text_file',{path:path.join(workspace,'report.md')})),/Browser report/);
  assert.equal((await call('edit_file',{path:path.join(workspace,'report.md'),edits:[{oldText:'Browser report',newText:'Updated report'}]})).isError,undefined);
  await call('move_file',{source:path.join(workspace,'report.md'),destination:path.join(workspace,'renamed.md')});
  assert.match(JSON.stringify(await call('search_files',{path:workspace,pattern:'**/*.md'})),/renamed.md/);
  assert.match(JSON.stringify(await call('list_directory',{path:workspace})),/renamed.md/);
  for(const target of [path.join(outside,'private.txt'),path.join(workspace,'..','outside','private.txt'),path.join(workspace,'escape','private.txt')]){
    assert.equal((await call('read_text_file',{path:target})).isError,true);
    assert.equal((await call('write_file',{path:target,content:'tampered'})).isError,true);
  }
  assert.equal(await readFile(path.join(outside,'private.txt'),'utf8'),'outside secret');
  await client.close();assert.equal(transport.pid,null);
});
