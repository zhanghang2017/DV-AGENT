import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,rm,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {Repository} from '../dist/desktop/repository.js';
import {DesktopApplication} from '../dist/desktop/application.js';
import {configureSearchEngine,searchURL} from '../dist/desktop/search-url.js';

const credentials={encrypt:async v=>Buffer.from('test:'+v).toString('base64'),decrypt:async v=>Buffer.from(v,'base64').toString().slice(5)};
const model={id:'m',name:'Model',model:'fixture',baseURL:'https://example.test/v1'};

async function openRepo(t){
  const directory=await mkdtemp(path.join(tmpdir(),'dv-prof-'));
  const repos=[];
  t.after(async()=>{for(const r of repos)await r.close().catch(()=>{});await rm(directory,{recursive:true,force:true,maxRetries:10});});
  await writeFile(path.join(directory,'models.json'),JSON.stringify([{...model,default:true}]));
  await writeFile(path.join(directory,'browser-v2.json'),JSON.stringify({settings:{},conversations:[]}));
  const r=new Repository(directory,credentials);
  repos.push(r);
  await r.load();
  return r;
}

test('profiles lifecycle isolates data and cascades delete while preserving models',async t=>{
  const r=await openRepo(t);
  assert.deepEqual(await r.call('profileList'),[]);
  assert.equal(await r.call('activeProfile'),null);

  const p0=await r.call('profileCreate',{});
  assert.equal(p0.name,p0.id);
  const p1=await r.call('profileCreate',{name:'工作'});
  assert.ok(p1.id);
  assert.equal(p1.partitionName,`persist:browser-${p1.id}`);

  const p2=await r.call('profileCreate',{name:'个人'});
  assert.notEqual(p1.id,p2.id);

  await r.call('historyRecord',{profileId:p1.id,url:'https://work.example/a',title:'Work',transition:'typed'});
  await r.call('historyRecord',{profileId:p2.id,url:'https://home.example/b',title:'Home'});
  await r.call('searchHistoryRecord',{profileId:p1.id,query:'dv-agent',engineId:'google'});
  await r.call('bookmarkSave',{profileId:p1.id,url:'https://work.example/a',title:'Work'});
  await r.call('newChat',{id:'c-work',profileId:p1.id,title:'Work Chat',modelId:'m',messages:[],traces:[],updated:1});
  await r.call('newChat',{id:'c-home',profileId:p2.id,title:'Home Chat',modelId:'m',messages:[],traces:[],updated:2});

  assert.equal((await r.call('historyList',{profileId:p1.id})).items.length,1);
  assert.equal((await r.call('historyList',{profileId:p2.id})).items.length,1);
  const suggest=await r.call('omniboxSuggest',{profileId:p1.id,query:'dv'});
  assert.equal(suggest.searchHistory.length,1);
  assert.equal(suggest.searchHistory[0].query,'dv-agent');

  const delRes=await r.call('profileDelete',{id:p1.id});
  assert.deepEqual(delRes.deletedChatIds,['c-work']);
  assert.equal((await r.call('historyList',{profileId:p1.id})).items.length,0);
  assert.equal((await r.call('searchHistoryList',{profileId:p1.id})).items.length,0);
  assert.equal(await r.call('chat',{id:'c-work'}),null);
  assert.ok(await r.call('chat',{id:'c-home'}));
  assert.equal(r.publicSettings().models.length,1);

  await r.call('clearBrowserData',{profileId:p2.id,since:0,history:true,searchHistory:true});
  assert.equal((await r.call('historyList',{profileId:p2.id})).items.length,0);
});

test('incognito AI conversations stay strictly in memory without touching SQLite',async t=>{
  const r=await openRepo(t);
  const app=new DesktopApplication(r,{status:'ready',state:{},request:async()=>({runId:'r1'}),stop:async()=>{}},()=>{},()=>{});
  app.setProfileContext('',true);
  const incId=await app.request('chat.new',{});
  assert.ok(incId);
  assert.equal((await app.request('chat.list',{})).items.length,1);
  assert.equal(await r.call('chat',{id:incId}),null);
  await app.clearIncognito();
  assert.equal((await app.request('chat.list',{})).items.length,0);
});

test('multi-search-engine configuration formats URLs',()=>{
  configureSearchEngine('google');
  assert.equal(searchURL('dv agent'),'https://www.google.com/search?q=dv%20agent');
  configureSearchEngine('baidu');
  assert.equal(searchURL('测试'),'https://www.baidu.com/s?wd=%E6%B5%8B%E8%AF%95');
  configureSearchEngine('custom','https://kagi.com/search?q={query}');
  assert.equal(searchURL('hello'),'https://kagi.com/search?q=hello');
  configureSearchEngine('bing');
});
