import test from 'node:test';
import assert from 'node:assert/strict';
import {matchingSlashItems,createSlashPicker} from '../dist/ui/slash-picker.js';
import {modeCommand,normalizeExecMode,createModeIndicator} from '../dist/ui/mode-picker.js';

const settings={mcp:[],skills:[{id:'guide',name:'Guide',description:'mode guide',enabled:true}]};

test('slash menu groups skills, the compact command, and exactly three modes',()=>{
  const items=matchingSlashItems(settings,'');
  assert.deepEqual(items.map(item=>item.category),['技能','指令','Mode','Mode','Mode']);
  assert.deepEqual(items.filter(item=>item.kind==='command').map(item=>item.command),['/compact']);
  assert.deepEqual(items.filter(item=>item.kind==='mode').map(item=>item.id),['ask','plan','craft']);
  assert.equal(items.find(item=>item.current).id,'craft');
  assert.deepEqual(matchingSlashItems(settings,'mode').map(item=>item.kind),['mode','mode','mode']);
  assert.deepEqual(matchingSlashItems(settings,'compact').map(item=>item.kind),['command']);
  assert.deepEqual(matchingSlashItems(settings,'guide').map(item=>item.kind),['skill']);
  assert.deepEqual(matchingSlashItems(settings,'missing'),[]);
  const collision={...settings,skills:[{id:'plan',name:'plan',enabled:true}]};
  assert.deepEqual(matchingSlashItems(collision,'plan').map(item=>item.kind),['mode']);
});

test('mode defaults and indicator hide Craft and keep Ask/Plan available in the slash menu',()=>{
  assert.equal(normalizeExecMode(null),'craft');
  assert.equal(normalizeExecMode('unknown'),'craft');
  assert.equal(modeCommand(' /PLAN '),'plan');
  assert.equal(modeCommand('/plan details'),undefined);
  let opened=0;
  const button={dataset:{},setAttribute(){}};
  const indicator=createModeIndicator({button,open:()=>opened++});
  indicator.render();assert.equal(button.hidden,true);
  indicator.render('plan');assert.equal(button.hidden,false);assert.equal(button.dataset.execMode,'plan');
  button.onclick();assert.equal(opened,1);
  indicator.render('ask',true);button.onclick();assert.equal(opened,1);
  indicator.render('craft');assert.equal(button.hidden,true);
});

test('group headings do not consume keyboard selection and Mode can open over an existing draft',t=>{
  class Element extends EventTarget {
    children=[];dataset={};attributes={};
    append(...nodes){this.children.push(...nodes);}
    replaceChildren(...nodes){this.children=nodes;}
    setAttribute(key,value){this.attributes[key]=value;}
    removeAttribute(key){delete this.attributes[key];}
    scrollIntoView(){}
    focus(){}
  }
  const document=new EventTarget();document.createElement=()=>new Element();
  globalThis.document=document;t.after(()=>delete globalThis.document);
  const input=new Element(),popup=new Element(),list=new Element(),selected=[];
  let busy=false;
  popup.hidden=true;
  const picker=createSlashPicker({input,popup,list,notice:new Element(),getSettings:()=>settings,
    getState:()=>({busy}),onSelect:item=>selected.push(item.id),onVisibilityChange:()=>{}});
  const type=value=>{input.value=value;input.selectionStart=input.selectionEnd=value.length;input.dispatchEvent(new Event('input'));picker.update();};
  const key=key=>Object.assign(new Event('keydown',{cancelable:true}),{key});
  type('/');
  assert.equal(list.children.filter(item=>item.className==='slash-category').length,3);
  picker.handleKey(key('ArrowDown'));picker.handleKey(key('Enter'));
  assert.deepEqual(selected,['compact']);
  type('保留我的草稿');picker.show('mode');
  assert.equal(input.value,'保留我的草稿');assert.equal(popup.hidden,false);
  picker.handleKey(key('ArrowDown'));picker.handleKey(key('Tab'));
  assert.deepEqual(selected,['compact','plan']);assert.equal(input.value,'保留我的草稿');
  busy=true;type('/ask');picker.handleKey(key('Enter'));
  assert.deepEqual(selected,['compact','plan']);
  picker.handleKey(key('Escape'));assert.equal(popup.hidden,true);
  type('/');input.dispatchEvent(new Event('compositionstart'));assert.equal(popup.hidden,true);
});
