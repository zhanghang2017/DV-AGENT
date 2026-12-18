import {EventEmitter} from 'node:events';
import vm from 'node:vm';

/** Small inspector transport for host permission/routing tests; engine behavior uses Electron smoke. */
export function evalPage(url='https://designer.test/app'){
  const calls=[],objects=new Map();
  let next=0,attached=false;
  const debuggerApi=new EventEmitter();
  const context=vm.createContext({});
  const remote=value=>{
    if(value===undefined)return {type:'undefined'};
    if(value===null||typeof value!=='object')return {type:typeof value,value};
    const objectId=String(++next);objects.set(objectId,value);
    return {type:'object',objectId,subtype:Array.isArray(value)?'array':undefined};
  };
  Object.assign(context,{window:context,document:{title:'Fixture'},atob:globalThis.atob,File:globalThis.File,Uint8Array:globalThis.Uint8Array,console:{log:(...args)=>debuggerApi.emit('message',{},'Runtime.consoleAPICalled',{type:'log',executionContextId:1,args:args.map(remote)})}});
  Object.assign(debuggerApi,{
    isAttached:()=>attached,
    attach:()=>{attached=true},detach:()=>{attached=false},
    sendCommand:async(method,params)=>{
      if(method==='Runtime.enable')debuggerApi.emit('message',{},'Runtime.executionContextCreated',{context:{id:1,uniqueId:'main',auxData:{frameId:'main-frame',isDefault:true}}});
      if(method==='Page.getFrameTree')return {frameTree:{frame:{id:'main-frame'}}};
      if(method==='Runtime.callFunctionOn'){
        calls.push(params);
        try{
          const fn=vm.runInContext(`(${params.functionDeclaration}\n)`,context);
          const value=await fn.apply(objects.get(params.objectId),(params.arguments??[]).map(a=>a.objectId?objects.get(a.objectId):a.value));
          return {result:remote(value)};
        }catch(error){return {exceptionDetails:{exception:{className:error.name,description:error.stack}}}}
      }
      if(method==='Runtime.getProperties')return {result:Object.entries(Object.getOwnPropertyDescriptors(objects.get(params.objectId))).map(([name,p])=>({name,enumerable:p.enumerable,...('value'in p?{value:remote(p.value)}:{get:{type:'function'}})}))};
      return {};
    },
  });
  const page={getURL:()=>url,isDevToolsOpened:()=>false,debugger:debuggerApi};
  return {page,calls,context};
}
