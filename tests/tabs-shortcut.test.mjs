import assert from 'node:assert/strict';
import test from 'node:test';
import {Tabs,buildOmniboxDirectSuggestion} from '../dist/desktop/tabs.js';

function mockWebContents(){
  let opened=false;
  const calls=[];
  return {
    calls,
    isDestroyed:()=>false,
    isDevToolsOpened:()=>opened,
    openDevTools(opts){opened=true;calls.push(['openDevTools',opts]);},
    closeDevTools(){opened=false;calls.push(['closeDevTools']);},
    send:(...args)=>calls.push(['send',...args]),
    focus:()=>calls.push(['focus'])
  };
}

function key(k,mods={}){
  return {type:'keyDown',key:k,control:false,shift:false,alt:false,meta:false,...mods};
}

test('F12 and Ctrl+Shift+I toggle DevTools on visible webpage tab and fall back to shell',()=>{
  const winWc=mockWebContents();
  const win={webContents:winWc};
  const tabs=new Tabs(win,{},()=>{},()=>{});
  const tabWc=mockWebContents();
  tabs.items.push({id:'t1',view:{webContents:tabWc},title:'Example',url:'https://example.com',revision:1,error:''});
  tabs.active='t1';

  assert.equal(tabs.shortcut(key('F12')),true);
  assert.deepEqual(tabWc.calls,[['openDevTools',{mode:'detach'}]]);
  assert.deepEqual(winWc.calls,[]);

  assert.equal(tabs.shortcut(key('I',{control:true,shift:true})),true);
  assert.deepEqual(tabWc.calls,[['openDevTools',{mode:'detach'}],['closeDevTools']]);

  // Internal dv:// pages hide the webpage view, so F12 targets the browser shell.
  tabs.items[0].url='dv://settings';
  assert.equal(tabs.shortcut(key('F12')),true);
  assert.deepEqual(winWc.calls,[['openDevTools',{mode:'detach'}]]);

  // New tab (empty url) also targets the browser shell.
  tabs.settings=false;
  tabs.items[0].url='';
  assert.equal(tabs.shortcut(key('F12')),true);
  assert.deepEqual(winWc.calls,[['openDevTools',{mode:'detach'}],['closeDevTools']]);
});

test('F12 with extra modifiers is ignored and Ctrl+L still focuses address bar',()=>{
  const winWc=mockWebContents();
  const tabs=new Tabs({webContents:winWc},{},()=>{},()=>{});
  assert.equal(tabs.shortcut(key('F12',{alt:true})),false);
  assert.equal(tabs.shortcut(key('l',{control:true})),true);
  assert.deepEqual(winWc.calls,[['send','app:event',{type:'focus-address'}],['focus']]);
});


test('select notifies resource cleanup only when changing the active tab',()=>{
  const tabs=new Tabs({}, {},()=>{},()=>{});
  tabs.items.push({id:'first'},{id:'second'});tabs.active='first';
  tabs.layout=()=>{};tabs.persist=()=>{};
  let changes=0;tabs.selectionChanged=()=>{changes++;};
  tabs.select('first');assert.equal(changes,0);
  tabs.select('second');assert.equal(changes,1);assert.equal(tabs.active,'second');
});

test('Ctrl+F, Ctrl+D, Ctrl+H, Ctrl+Shift+O, and Ctrl+zoom shortcuts dispatch expected actions',()=>{
  const winWc=mockWebContents();
  let factor=1;
  const findEvents=[];
  const openedInternal=[];
  const tabWc={...mockWebContents(),getZoomFactor:()=>factor,setZoomFactor:(v)=>{factor=v;},stopFindInPage:()=>{}};
  const tabs=new Tabs({webContents:winWc,isDestroyed:()=>false,getContentSize:()=>[1200,800]},{},()=>{},()=>{},()=>{},()=>{},()=>{},()=>{},e=>findEvents.push(e));
  tabs.openInternal=(url)=>{openedInternal.push(url);return 'internal-1';};
  tabs.items.push({id:'t1',view:{webContents:tabWc,setBounds:()=>{},setVisible:()=>{}},title:'Example',url:'https://example.com',revision:1,error:''});
  tabs.active='t1';

  assert.equal(tabs.shortcut(key('f',{control:true})),true);
  assert.equal(tabs.findOpen,true);
  assert.deepEqual(findEvents,[{type:'find-open'}]);
  assert.equal(tabs.shortcut(key('d',{control:true})),true);
  assert.equal(tabs.shortcut(key('h',{control:true})),true);
  assert.equal(tabs.shortcut(key('o',{control:true,shift:true})),true);
  assert.deepEqual(openedInternal,['dv://history','dv://bookmarks']);
  assert.equal(tabs.shortcut(key('=',{control:true})),true);
  assert.equal(factor,1.1);
  assert.equal(tabs.shortcut(key('-',{control:true})),true);
  assert.equal(factor,1);
  assert.equal(tabs.shortcut(key('=',{control:true})),true);
  assert.equal(tabs.shortcut(key('0',{control:true})),true);
  assert.equal(factor,1);
  assert.equal(tabs.shortcut({type:'keyDown',key:'+',code:'NumpadAdd',control:true,shift:false,alt:false,meta:false}),true);
  assert.equal(factor,1.1);
  assert.equal(tabs.shortcut({type:'keyDown',key:'-',code:'NumpadSubtract',control:true,shift:false,alt:false,meta:false}),true);
  assert.equal(factor,1);
  assert.equal(tabs.shortcut({type:'keyDown',key:'+',code:'NumpadAdd',control:true,shift:false,alt:false,meta:false}),true);
  assert.equal(tabs.shortcut({type:'keyDown',key:'0',code:'Numpad0',control:true,shift:false,alt:false,meta:false}),true);
  assert.equal(factor,1);
  assert.ok(winWc.calls.some(([m,,e])=>m==='send'&&e?.type==='bookmark-toggle'));
});

test('Ctrl+F does not open find overlay on internal dv:// pages',()=>{
  const winWc=mockWebContents();
  const findEvents=[];
  const tabs=new Tabs({webContents:winWc,isDestroyed:()=>false,getContentSize:()=>[1200,800]},{},()=>{},()=>{},()=>{},()=>{},()=>{},()=>{},e=>findEvents.push(e));
  tabs.items.push({id:'t-int',view:{webContents:mockWebContents(),setBounds:()=>{},setVisible:()=>{}},title:'书签',url:'dv://bookmarks',revision:1,error:''});
  tabs.active='t-int';
  assert.equal(tabs.shortcut(key('f',{control:true})),true);
  assert.equal(tabs.findOpen,false);
  assert.deepEqual(findEvents,[]);
});

test('Ctrl+Shift+N dispatches new incognito window callback',()=>{
  const winWc=mockWebContents();
  let incognitoCount=0;
  const tabs=new Tabs({webContents:winWc,isDestroyed:()=>false,getContentSize:()=>[1200,800]},{},()=>{},()=>{},()=>{},()=>{},()=>{},()=>{},()=>{},undefined,undefined,undefined,()=>{incognitoCount++;});
  assert.equal(tabs.shortcut(key('n',{control:true,shift:true})),true);
  assert.equal(incognitoCount,1);
  assert.equal(tabs.shortcut(key('n',{control:true})),false);
});

test('buildOmniboxDirectSuggestion handles empty, domain, and search queries',()=>{
  assert.equal(buildOmniboxDirectSuggestion('   '),null);
  assert.deepEqual(buildOmniboxDirectSuggestion('example.com'),{kind:'navigate',title:'https://example.com/',url:'https://example.com/'});
  const search=buildOmniboxDirectSuggestion('天气预报');
  assert.equal(search?.kind,'search-direct');
  assert.equal(search?.query,'天气预报');
  assert.match(search?.url??'',/^使用 .+ 搜索$/);
});
