import assert from 'node:assert/strict';
import test from 'node:test';
import {Tabs} from '../dist/desktop/tabs.js';

function createMockTab(id,url=''){
  const calls=[];
  let destroyed=false;
  const view={
    setBounds:(b)=>calls.push(['setBounds',b]),
    setVisible:(v)=>calls.push(['setVisible',v]),
    webContents:{
      isDestroyed:()=>destroyed,
      isLoading:()=>false,
      navigationHistory:{canGoBack:()=>false,canGoForward:()=>false},
      reload:()=>calls.push(['reload']),
      reloadIgnoringCache:()=>calls.push(['reloadIgnoringCache']),
      close:()=>{destroyed=true;calls.push(['close']);},
      session:{
        clearCache:async()=>{calls.push(['clearCache']);}
      }
    }
  };
  return {id,view,title:id,url,favicon:'',revision:1,error:'',calls};
}

function createHarness(urls=['https://a.test','https://b.test','https://c.test']){
  const removedViews=[];
  const closedIds=[];
  let emits=0;
  let saves=0;
  const win={
    getContentSize:()=>[1200,800],
    contentView:{removeChildView:(v)=>removedViews.push(v)},
    webContents:{send:()=>{},focus:()=>{}}
  };
  const store={tabs:{urls:[],active:0},save:async()=>{saves++;}};
  const tabs=new Tabs(win,store,()=>{emits++;},(id)=>{closedIds.push(id);});
  for(const [i,url] of urls.entries()){
    tabs.items.push(createMockTab(`t${i+1}`,url));
  }
  tabs.active=tabs.items[0]?.id??'';
  return {tabs,removedViews,closedIds,getEmits:()=>emits,getSaves:()=>saves};
}

test('reload and reloadClearCache target specific tab and clear HTTP cache before hard reload',async()=>{
  const {tabs}=createHarness(['https://a.test','']);
  tabs.active='t2';

  tabs.reload('t1');
  assert.deepEqual(tabs.items[0].calls,[['reload']]);
  tabs.reload('t2');
  assert.deepEqual(tabs.items[1].calls,[]);

  await tabs.reloadClearCache('t1');
  assert.deepEqual(tabs.items[0].calls,[['reload'],['clearCache'],['reloadIgnoringCache']]);
  await tabs.reloadClearCache('t2');
  assert.deepEqual(tabs.items[1].calls,[]);
});

test('closeRight closes tabs to the right and switches active to kept tab when needed',()=>{
  const {tabs,removedViews,closedIds,getEmits,getSaves}=createHarness(['https://a.test','https://b.test','https://c.test']);
  tabs.active='t3';
  const view2=tabs.items[1].view;
  const view3=tabs.items[2].view;

  tabs.closeRight('t1');
  assert.deepEqual(tabs.items.map(t=>t.id),['t1']);
  assert.equal(tabs.active,'t1');
  assert.deepEqual(closedIds,['t2','t3']);
  assert.deepEqual(removedViews,[view2,view3]);
  assert.equal(getEmits(),1);
  assert.equal(getSaves(),1);

  // Calling closeRight on the rightmost tab is a no-op.
  tabs.closeRight('t1');
  assert.equal(getEmits(),1);
});

test('closeOthers keeps target tab and cleans up all other tabs once',()=>{
  const {tabs,closedIds,getEmits}=createHarness(['https://a.test','https://b.test','https://c.test']);
  tabs.active='t1';

  tabs.closeOthers('t2');
  assert.deepEqual(tabs.items.map(t=>t.id),['t2']);
  assert.equal(tabs.active,'t2');
  assert.deepEqual(closedIds,['t1','t3']);
  assert.equal(getEmits(),1);
});

test('duplicate delegates to create with afterId and reload shortcuts dispatch normal/hard reload',async()=>{
  const {tabs}=createHarness(['https://a.test','https://b.test']);
  const created=[];
  tabs.create=(url,options)=>{created.push({url,options});return 't-dup';};

  assert.equal(tabs.duplicate('t1'),'t-dup');
  assert.deepEqual(created,[{url:'https://a.test',options:{afterId:'t1'}}]);

  assert.equal(tabs.shortcut({type:'keyDown',key:'F5',control:false,shift:false,alt:false,meta:false}),true);
  assert.equal(tabs.shortcut({type:'keyDown',key:'r',control:true,shift:false,alt:false,meta:false}),true);
  assert.equal(tabs.shortcut({type:'keyDown',key:'R',control:true,shift:true,alt:false,meta:false}),true);
  await new Promise(resolve=>setTimeout(resolve,0));
  assert.deepEqual(tabs.items[0].calls,[['reload'],['reload'],['clearCache'],['reloadIgnoringCache']]);
});
