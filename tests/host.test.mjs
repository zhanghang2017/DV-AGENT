import test from 'node:test';
import assert from 'node:assert/strict';
import {DesktopHost} from '../dist/desktop/host.js';
import {bounded} from '../dist/desktop/control.js';

const tabs=()=>({get:id=>{if(id!=='t')throw new Error('closed');return {id,revision:1,view:{webContents:{getURL:()=> 'https://example.test',executeJavaScriptInIsolatedWorld:async()=>({done:true})}}};}});
test('host rejects unknown and stale run ids and disallows unregistered capabilities',async()=>{
  const host=new DesktopHost(tabs(),()=>{},()=>{},()=>false);
  await assert.rejects(host.execute('browser.run',{runId:'unknown',name:'browser_read',args:{}}),/失效/);
  host.register({runId:'r',chatId:'c',tabId:'t'});
  await assert.rejects(host.execute('secret.other',{runId:'r'}),/不支持/);
  await assert.rejects(host.execute('authorization.request',{runId:'r',scope:'mcp:disabled'}),/未启用/);
  host.finish('r');
  await assert.rejects(host.execute('browser.run',{runId:'r',name:'browser_read',args:{}}),/失效/);
});
test('session permission is revoked on backend reset and abort clears pending authorization',async()=>{
  const host=new DesktopHost(tabs(),()=>{},()=>{},()=>true);
  host.register({runId:'r',chatId:'c',tabId:'t'});
  const first=host.execute('authorization.request',{runId:'r',scope:'mcp:s',detail:'test'});
  host.answer(host.permission.id,'session');await first;
  await host.execute('authorization.request',{runId:'r',scope:'mcp:s'});
  assert.equal(host.permission,undefined);
  host.reset();host.register({runId:'r2',chatId:'c',tabId:'t'});
  const pending=host.execute('authorization.request',{runId:'r2',scope:'mcp:s'});
  assert.ok(host.permission);host.cancel('r2');await assert.rejects(pending);assert.equal(host.permission,undefined);
});
test('tool timeout reports unknown result without retrying',async()=>{
  let calls=0;const operation=()=>{calls++;return new Promise(()=>{});};
  await assert.rejects(bounded(operation(),new AbortController().signal,10),/结果未知/);assert.equal(calls,1);
});

test('changing an MCP directory revokes its grant without clearing other permissions',async()=>{
  const host=new DesktopHost(tabs(),()=>{},()=>{},()=>true);
  host.register({runId:'r',chatId:'c',tabId:'t'});
  const first=host.execute('authorization.request',{runId:'r',scope:'mcp:builtin-filesystem'});
  host.answer(host.permission.id,'session');await first;
  host.revokeMcp('builtin-filesystem');
  const next=host.execute('authorization.request',{runId:'r',scope:'mcp:builtin-filesystem'});
  assert.ok(host.permission);host.answer(host.permission.id,'deny');await assert.rejects(next,/拒绝/);
  host.finish('r');
});
test('cross-origin redirect during browser_navigate requires re-authorization',async()=>{
  const tab={id:'t',url:'https://start.test/page',revision:1,view:{webContents:{getURL:()=>tab.url}}};
  const mockTabs={
    get:()=>tab,
    navigate:async()=>{tab.url='https://redirected.test/secret';}
  };
  const scopes=[];
  const host=new DesktopHost(mockTabs,()=>{
    if(host.permission){scopes.push(host.permission.scope);host.answer(host.permission.id,'once');}
  },()=>{},()=>false);
  host.register({runId:'r',chatId:'c',tabId:'t'});
  const res=await host.execute('browser.run',{runId:'r',name:'browser_navigate',args:{url:'https://start.test/page'}});
  assert.deepEqual(scopes,['web:https://start.test','web:https://redirected.test']);
  assert.equal(res.result.url,'https://redirected.test/secret');
});
