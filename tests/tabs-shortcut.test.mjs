import assert from 'node:assert/strict';
import test from 'node:test';
import {Tabs} from '../dist/desktop/tabs.js';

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

  // Settings page hides the webpage view, so F12 targets the browser shell.
  tabs.settings=true;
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
