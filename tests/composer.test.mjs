import test from 'node:test';
import assert from 'node:assert/strict';
import {createComposer} from '../dist/ui/composer.js';
import {createSkillPicker,matchingSkills,skillQuery} from '../dist/ui/skill-picker.js';

test('skill suggestions match an initial command and skip URLs, paths and ordinary text',()=>{
  for(const [draft,expected] of [['/',''],[' /FIG','fig'],['/图层','图层'],['/figma ',null],['https://figma.com',null],['C:/project',null],['/home/user',null],['读取 /figma',null],['/figma\n',null]]){
    assert.equal(skillQuery(draft,draft.length),expected,draft);
  }
  assert.equal(skillQuery('/figma',2),null);
});

test('skill suggestions show Figma status, filter enabled skills, and disambiguate duplicate names',()=>{
  const settings={mcp:[],builtinSkills:[{id:'builtin-figma',name:'Figma 读稿',description:'读取图层',command:'/figma',
    serviceId:'builtin-figma',requiresCredentials:true}],skills:[
    {id:'one',name:'Guide',description:'Design layout',enabled:true,directory:'C:/one'},
    {id:'two',name:'Guide',description:'Chart report',enabled:true,directory:'C:/two'},
    {id:'off',name:'Hidden Guide',description:'Design layout',enabled:false,directory:'C:/off'},
  ]};
  assert.deepEqual(matchingSkills(settings,'').map(item=>item.id),['builtin-figma','one','two']);
  assert.equal(matchingSkills(settings,'fig')[0].status,'未配置令牌');
  assert.deepEqual(matchingSkills(settings,'guide').map(item=>item.status),['C:/one','C:/two']);
  assert.deepEqual(matchingSkills(settings,'report').map(item=>item.id),['two']);
  assert.deepEqual(matchingSkills(settings,'missing'),[]);
  settings.builtinSkills[0].command='/review';
  assert.equal(matchingSkills(settings,'review')[0].command,'/review');
});

test('Tab confirms the highlighted skill and leaves normal focus navigation available',t=>{
  class Element extends EventTarget {
    children=[];
    append(...nodes){this.children.push(...nodes);}
    replaceChildren(...nodes){this.children=nodes;}
    setAttribute(){}
    removeAttribute(){}
    scrollIntoView(){}
    focus(){this.focused=true;}
  }
  const document=new EventTarget();
  document.createElement=()=>new Element();
  globalThis.document=document;
  t.after(()=>{delete globalThis.document;});
  const input=new Element(),popup=new Element(),selected=[];
  popup.hidden=true;
  const picker=createSkillPicker({input,popup,list:new Element(),notice:new Element(),
    getSettings:()=>({mcp:[],skills:[{id:'first',name:'First',enabled:true},{id:'second',name:'Second',enabled:true}]}),
    onSelect:item=>selected.push(item.id),onVisibilityChange:()=>{}});
  const type=value=>{input.value=value;input.selectionStart=input.selectionEnd=value.length;picker.update();};
  const key=(name,extra)=>Object.assign(new Event('keydown',{cancelable:true}),{key:name,...extra});
  type('/');picker.handleKey(key('ArrowDown'));
  const tab=key('Tab');
  assert.equal(picker.handleKey(tab),true);
  assert.equal(tab.defaultPrevented,true);
  assert.deepEqual(selected,['second']);
  assert.ok(popup.hidden&&input.focused);
  assert.equal(picker.handleKey(key('Tab')),false);
  type('/');assert.equal(picker.handleKey(key('Tab',{shiftKey:true})),false);
  type('/missing');assert.equal(picker.handleKey(key('Tab')),false);
  type('/');assert.equal(picker.handleKey(key('Tab',{isComposing:true})),true);
  assert.deepEqual(selected,['second']);
});

const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b;});return {promise,resolve,reject};};
function fixture(options={}){
  const state={ready:true,running:false,hasModel:true,text:'  hello  ',sent:[],stops:0,configured:0,...options};
  const composer=createComposer({status:()=>state,getText:()=>state.text,setText:text=>{state.text=text;},
    getFallbackText:()=>state.fallbackText??'',
    submit:async text=>{state.sent.push(text);await state.sendGate?.promise;state.running=true;},
    stop:async()=>{state.stops++;await state.stopGate?.promise;state.running=false;},
    configure:()=>state.configured++,changed:()=>{}});
  return {state,composer};
}
test('a selected command makes an empty draft sendable while a question takes precedence',async()=>{
  const {state,composer}=fixture({text:'',fallbackText:'/figma'});
  assert.equal(composer.phase(),'ready');
  await composer.send();
  assert.deepEqual(state.sent,['/figma']);
  assert.equal(state.text,'');
  await composer.stop();
  state.text='  这个画板用了哪些颜色？  ';
  await composer.send();
  assert.deepEqual(state.sent,['/figma','这个画板用了哪些颜色？']);
});
test('a failed command-only send leaves the empty draft ready to retry',async()=>{
  const sendGate=deferred(),{state,composer}=fixture({text:'',fallbackText:'/figma',sendGate});
  const sending=composer.send();
  sendGate.reject(new Error('offline'));await assert.rejects(sending,/offline/);
  assert.equal(state.text,'');assert.equal(composer.phase(),'ready');
  state.sendGate=null;await composer.send();
  assert.deepEqual(state.sent,['/figma','/figma']);
});
test('submission lock covers repeated clicks and Enter before the host acknowledges',async()=>{
  const sendGate=deferred(),{state,composer}=fixture({sendGate});
  const sending=composer.send();assert.equal(composer.phase(),'submitting');
  await composer.send();await composer.send();assert.deepEqual(state.sent,['hello']);
  sendGate.resolve();await sending;assert.equal(state.text,'');assert.equal(composer.phase(),'running');
});
test('editing the next draft while submitting preserves it after acknowledgement',async()=>{
  const sendGate=deferred(),{state,composer}=fixture({sendGate});const sending=composer.send();
  state.text='next message';sendGate.resolve();await sending;assert.equal(state.text,'next message');
  await composer.send();assert.equal(state.sent.length,1);
  await composer.stop();assert.equal(composer.phase(),'ready');
});
test('failed submission keeps the draft and permits a manual retry without automatic resending',async()=>{
  const sendGate=deferred(),{state,composer}=fixture({sendGate});const sending=composer.send();
  sendGate.reject(new Error('offline'));await assert.rejects(sending,/offline/);
  assert.equal(state.text,'  hello  ');assert.equal(composer.phase(),'ready');assert.equal(state.sent.length,1);
  state.sendGate=null;await composer.send();assert.equal(state.sent.length,2);
});
test('empty, whitespace and offline submissions never reach the host; missing model opens configuration',async()=>{
  const {state,composer}=fixture({text:'   '});await composer.send();assert.equal(composer.phase(),'empty');
  state.text='hello';state.ready=false;await composer.send();assert.equal(composer.phase(),'offline');
  state.ready=true;state.hasModel=false;await composer.send();assert.equal(state.configured,1);assert.equal(state.sent.length,0);
});
test('stop lock prevents duplicate cancellation and failure restores the active task control',async()=>{
  const stopGate=deferred(),{state,composer}=fixture({running:true,stopGate});const stopping=composer.stop();
  assert.equal(composer.phase(),'stopping');await composer.stop();await composer.send();assert.equal(state.stops,1);assert.equal(state.sent.length,0);
  stopGate.reject(new Error('cancel failed'));await assert.rejects(stopping,/cancel failed/);assert.equal(composer.phase(),'running');assert.equal(state.text,'  hello  ');
  state.stopGate=null;await composer.stop();assert.equal(composer.phase(),'ready');assert.equal(state.stops,2);
});
test('a task completing while cancellation is pending returns to the actual idle state',async()=>{
  const stopGate=deferred(),{state,composer}=fixture({running:true,stopGate});const stopping=composer.stop();
  state.running=false;assert.equal(composer.phase(),'stopping');stopGate.resolve();await stopping;
  assert.equal(composer.phase(),'ready');
});
