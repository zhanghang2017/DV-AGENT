import test from 'node:test';
import assert from 'node:assert/strict';

function createMockElement(tag){
  const listeners=new Map();
  let _open=false;
  const el={
    tagName:tag.toUpperCase(),
    className:'',
    dataset:{},
    hidden:false,
    title:'',
    textContent:'',
    children:[],
    parentNode:null,
    get firstChild(){return this.children[0]??null;},
    get nextSibling(){
      if(!this.parentNode)return null;
      const i=this.parentNode.children.indexOf(this);
      return i>=0?this.parentNode.children[i+1]??null:null;
    },
    get open(){return _open;},
    set open(v){
      const next=Boolean(v);
      if(_open===next)return;
      _open=next;
      for(const fn of listeners.get('toggle')??[])fn({type:'toggle',target:this});
    },
    append(...nodes){for(const n of nodes)this.insertBefore(n,null);},
    insertBefore(node,ref){
      if(node.parentNode)node.parentNode.removeChild(node);
      node.parentNode=this;
      const idx=ref?this.children.indexOf(ref):-1;
      if(idx>=0)this.children.splice(idx,0,node);
      else this.children.push(node);
      return node;
    },
    removeChild(node){
      const idx=this.children.indexOf(node);
      if(idx>=0){this.children.splice(idx,1);node.parentNode=null;}
    },
    remove(){this.parentNode?.removeChild(this);},
    addEventListener(type,fn){
      if(!listeners.has(type))listeners.set(type,[]);
      listeners.get(type).push(fn);
    },
    querySelectorAll(){return [];}
  };
  return el;
}

globalThis.document={createElement:tag=>createMockElement(tag)};

const {createTurnView}=await import('../src/ui/turn-view.js');

function makeEntry(message){
  const node=createMockElement('div');
  const body=createMockElement('div');
  const footer=createMockElement('div');
  node.append(body,footer);
  return {message,node,body,footer};
}

test('createTurnView expands during live run, shows live phase + elapsed, and collapses on completion',()=>{
  const root=createMockElement('div');
  const view=createTurnView(root);
  const run={runId:'r1',status:'running',timing:{runId:'r1',elapsedMs:12000}};
  const msg1={_position:0,role:'assistant',runId:'r1',content:'Checking...',tool_calls:[{id:'c1'}]};
  const entries=new Map([[0,makeEntry(msg1)]]);

  view.render([msg1],entries,[],run);
  view.phase('正在执行 browser_search');

  const section=root.children[0];
  const details=section.children[0];
  const label=details.children[0].children[0];
  assert.equal(details.open,true);
  assert.equal(details.hidden,false);
  assert.equal(details.dataset.live,'true');
  assert.equal(label.textContent,'正在执行 browser_search · 12s');

  view.tick({runId:'r1',elapsedMs:38000});
  assert.equal(label.textContent,'正在执行 browser_search · 38s');

  const msg2={_position:1,role:'assistant',runId:'r1',content:'Final answer'};
  entries.set(1,makeEntry(msg2));
  view.render([msg1,msg2],entries,[{runId:'r1',status:'completed',timing:{elapsedMs:42000},answerMessageIndex:1}],null);

  assert.equal(details.open,false);
  assert.equal(details.hidden,false);
  assert.equal(details.dataset.live,'false');
  assert.equal(label.textContent,'Worked for 42s');
  assert.equal(section.children[1].hidden,false);
});

test('createTurnView respects manual user toggle and hides details for plain single-message Q&A',()=>{
  const root=createMockElement('div');
  const view=createTurnView(root);
  const run={runId:'r2',status:'running',timing:{runId:'r2',elapsedMs:3000}};
  const msg={_position:0,role:'assistant',runId:'r2',content:'Hello!',tool_calls:[{id:'c1'}]};
  const entries=new Map([[0,makeEntry(msg)]]);

  view.render([msg],entries,[],run);
  const details=root.children[0].children[0];
  assert.equal(details.open,true);

  // Simulate user manually collapsing while live
  details.open=false;
  view.render([msg],entries,[],run);
  assert.equal(details.open,false);

  // Plain Q&A completed turn with no reasoning or tool calls hides details
  const root2=createMockElement('div');
  const view2=createTurnView(root2);
  const plain={_position:0,role:'assistant',runId:'r3',content:'Just an answer'};
  view2.render([plain],new Map([[0,makeEntry(plain)]]),[{runId:'r3',status:'completed',timing:{elapsedMs:1000},answerMessageIndex:0}],null);
  assert.equal(root2.children[0].children[0].hidden,true);
  assert.equal(root2.children[0].children[1].hidden,false);
  assert.equal(root2.children[0].children[2].hidden,true);

  // Run with artifacts renders delivery card with preview/open/reveal buttons
  const root3=createMockElement('div');
  const view3=createTurnView(root3);
  const ans={_position:0,role:'assistant',runId:'r4',content:'Done'};
  view3.render([ans],new Map([[0,makeEntry(ans)]]),[{
    runId:'r4',chatId:'c4',status:'succeeded',timing:{elapsedMs:1200},answerMessageIndex:0,
    artifacts:[{id:'a1',name:'dashboard.html',path:'C:/tmp/dashboard.html',previewUrl:'artifact://chat/'+'0'.repeat(64)+'/dashboard.html',sizeBytes:2048,updatedAt:1}],
  }],null);
  const artifactsContainer=root3.children[0].children[2];
  assert.equal(artifactsContainer.hidden,false);
  assert.equal(artifactsContainer.children.length,1);
  assert.equal(artifactsContainer.children[0].dataset.artifactName,'dashboard.html');
});
