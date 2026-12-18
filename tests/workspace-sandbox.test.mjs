import test from 'node:test';
import assert from 'node:assert/strict';
import {setImmediate,setTimeout} from 'node:timers/promises';
import {createRequire} from 'node:module';
import {WorkspaceSandbox,takeModalCredentials} from '../dist/desktop/workspace-exec.js';
const {NotFoundError}=createRequire(import.meta.url)('modal');

function harness(){
  const calls=[];
  const stream=value=>new ReadableStream({start(controller){controller.enqueue(Buffer.from(value));controller.close();}});
  const remote={
    filesystem:{
      makeDirectory:async path=>calls.push(['mkdir',path]),
      writeBytes:async (bytes,path)=>calls.push(['write',path,bytes.toString()]),
    },
    exec:async (argv,params)=>{
      calls.push(['exec',argv,params]);
      const output=argv[4];
      const value=output?'value,count':'中文输出';
      return {wait:async()=>0,stdout:stream(value),stderr:stream('')};
    },
    terminate:async ()=>calls.push(['terminate']),
    detach:()=>calls.push(['detach']),
  };
  const app={name:'test-app'};
  const image={id:'test-image'};
  const client={
    apps:{fromName:async (...args)=>{calls.push(['app',...args]);return app;}},
    images:{fromName:async name=>{calls.push(['image',name]);return image;}},
    sandboxes:{
      create:async (app,image,params)=>{calls.push(['create',app,image,params]);return remote;},
      fromName:async (...args)=>{calls.push(['reconcile',...args]);return remote;},
    },
  };
  const options={
    args:{code:'print("中文输出")',inputs:[{artifact:'source.csv',name:'source.csv'}],outputs:['result.csv'],timeoutMs:30_001},
    readInput:async input=>{assert.equal(input.artifact,'source.csv');calls.push(['read']);return Buffer.from('source');},
    publish:async(name,data)=>{calls.push(['publish',name]);return {name,data:data.toString()};},
    authorize:async()=>calls.push(['authorize']),
    signal:new AbortController().signal,
  };
  return {calls,remote,client,options};
}

test('Modal credentials are removed from the environment inherited by child processes',()=>{
  const env={MODAL_TOKEN_ID:'process-id',PATH:'existing-path'};
  const file=new Map([['MODAL_TOKEN_ID','file-id'],['MODAL_TOKEN_SECRET','file-secret']]);
  assert.deepEqual(takeModalCredentials(env,file),{tokenId:'process-id',tokenSecret:'file-secret'});
  assert.deepEqual(env,{PATH:'existing-path'});
  const inherited={MODAL_TOKEN_ID:'process-id',MODAL_TOKEN_SECRET:'process-secret'};
  assert.deepEqual(takeModalCredentials(inherited,file),{tokenId:'process-id',tokenSecret:'process-secret'});
  assert.deepEqual(inherited,{});
});

test('Modal analysis uploads approved inputs, exports declared files and terminates',async()=>{
  const {calls,client,options}=harness();
  const sandbox=new WorkspaceSandbox(client);
  assert.equal((await sandbox.status(options.signal)).available,true);
  assert.deepEqual(calls.map(call=>call[0]),['app','image']);
  const result=await sandbox.execute(options);
  assert.equal(result.stdout,'中文输出');
  assert.deepEqual(result.artifacts,[{name:'result.csv',data:'value,count'}]);
  assert.deepEqual(calls.filter(call=>call[0]==='write'),[
    ['write','/inputs/.dv-code.py','print("中文输出")'],['write','/inputs/source.csv','source'],
  ]);
  const permissions=calls.findIndex(call=>call[0]==='authorize');
  assert.ok(permissions<calls.findIndex(call=>call[0]==='create'));
  assert.ok(permissions<calls.findIndex(call=>call[0]==='read'));
  const params=calls.find(call=>call[0]==='create')[3];
  assert.equal(params.blockNetwork,true);
  assert.equal(params.memoryLimitMiB,1024);
  assert.equal(params.cpuLimit,1);
  assert.equal(params.timeoutMs,46_000);
  for(const key of ['env','secrets','volumes','cloudBucketMounts'])assert.equal(params[key],undefined);
  const steps=calls.filter(call=>call[0]==='exec');
  assert.match(steps[0][1][3],/os\.setuid\(65532\)/);
  assert.match(steps[1][1][3],/O_NOFOLLOW/);
  assert.equal(steps[1][1][4],'result.csv');
  assert.deepEqual(calls.slice(-2),[['terminate'],['detach']]);
  await assert.rejects(sandbox.execute({...options,args:{code:'pass',outputs:['../outside']}}),/非法字符/);
  await assert.rejects(sandbox.execute({...options,args:{command:'echo legacy'}}),{code:'WORKSPACE_CONTRACT_CHANGED'});
});

test('Modal stops before upload when authorization is denied or the environment is unavailable',async()=>{
  const {calls,client,options}=harness();
  const sandbox=new WorkspaceSandbox(client);
  const deny=Object.assign(new Error('denied'),{code:'WEB_AUTH_DENIED'});
  await assert.rejects(sandbox.execute({...options,authorize:async()=>{throw deny;}}),deny);
  assert.deepEqual(calls.map(call=>call[0]),['app','image']);
  const missing=new WorkspaceSandbox();
  assert.equal((await missing.status(options.signal)).available,false);
  await assert.rejects(missing.execute(options),{code:'SANDBOX_UNAVAILABLE'});
  client.images.fromName=async()=>{throw new Error('sensitive SDK details');};
  assert.doesNotMatch((await new WorkspaceSandbox(client).status(options.signal)).message,/sensitive/);
});

test('Modal initializes a missing image once and reuses the prepared version',async()=>{
  const {calls,client,options}=harness();
  client.images.fromName=async()=>{throw new NotFoundError('image absent');};
  client.images.fromRegistry=base=>({
    dockerfileCommands:commands=>({
      build:async()=>{
        calls.push(['build',base,commands]);
        return {publish:async name=>calls.push(['tag',name])};
      },
    }),
  });
  const sandbox=new WorkspaceSandbox(client);
  assert.equal((await sandbox.status(options.signal)).available,false);
  await Promise.all([sandbox.initialize(),sandbox.initialize()]);
  assert.equal((await sandbox.status(options.signal)).available,true);
  assert.equal(calls.filter(call=>call[0]==='build').length,1);
  assert.match(calls.find(call=>call[0]==='tag')[1],/^dv-agent-analysis:dv-agent-analysis-v2-[a-f0-9]{16}$/);
});

test('AI startup shares in-flight Modal setup and reports readiness without creating a sandbox',async()=>{
  const {calls,client,options}=harness();
  const existingImage=client.images.fromName;
  const gate=Promise.withResolvers();
  client.images.fromName=async name=>{await gate.promise;return existingImage(name);};
  const statuses=[];
  const sandbox=new WorkspaceSandbox(client,undefined,()=>statuses.push(sandbox.preparationStatus));
  const opened=sandbox.initialize();
  assert.deepEqual(await sandbox.status(options.signal),{available:false,message:'Modal 分析环境正在初始化'});
  assert.equal(sandbox.initialize(),opened);
  assert.equal(calls.some(call=>call[0]==='create'||call[0]==='write'),false);
  gate.resolve();
  await opened;
  await sandbox.initialize();
  assert.deepEqual(calls.map(call=>call[0]),['app','image']);
  assert.deepEqual(statuses.map(status=>status.available),[false,true]);
});

test('failed automatic initialization can retry on the next AI open',async()=>{
  const {calls,client}=harness();
  const lookup=client.apps.fromName;
  client.apps.fromName=async()=>{throw new Error('network unavailable');};
  const sandbox=new WorkspaceSandbox(client);
  await assert.rejects(sandbox.initialize(),{code:'SANDBOX_UNAVAILABLE'});
  assert.match(sandbox.preparationStatus.message,/初始化失败/);
  client.apps.fromName=lookup;
  await sandbox.initialize();
  assert.equal(sandbox.preparationStatus.available,true);
  assert.deepEqual(calls.map(call=>call[0]),['app','image']);
});

test('Modal does not publish when output validation fails and preserves stdout',async()=>{
  const {calls,client,options,remote}=harness();
  const exec=remote.exec;
  remote.exec=async (...args)=>{
    const result=await exec(...args);
    return args[0][4]==='bad.csv'?{...result,wait:async()=>1}:result;
  };
  const outcome=await new WorkspaceSandbox(client).execute({
    ...options,args:{...options.args,outputs:['result.csv','bad.csv']},
  });
  assert.equal(outcome.ok,false);
  assert.equal(outcome.effectState,'none');
  assert.equal(outcome.errorCode,'WORKSPACE_EXPORT_FAILED');
  assert.match(outcome.stderr,/bad\.csv/);
  assert.equal(calls.some(call=>call[0]==='publish'),false);
  assert.deepEqual(calls.slice(-2),[['terminate'],['detach']]);
});

test('Modal cancels a pending create and terminates its late sandbox',async()=>{
  const {calls,client,options,remote}=harness();
  const abort=new AbortController();
  const creation=Promise.withResolvers();
  const started=Promise.withResolvers();
  client.sandboxes.create=()=>{
    started.resolve();
    return creation.promise;
  };
  const sandbox=new WorkspaceSandbox(client);
  const execution=sandbox.execute({...options,signal:abort.signal});
  await started.promise;
  abort.abort();
  await assert.rejects(execution,{name:'AbortError'});
  creation.resolve(remote);
  await setImmediate();
  assert.deepEqual(calls.slice(-2),[['terminate'],['detach']]);
  assert.equal(calls.some(call=>call[0]==='write'),false);
});

test('Modal reconciles an ambiguous create by its unique sandbox name',async()=>{
  const {calls,client,options}=harness();
  client.sandboxes.create=async (...args)=>{
    calls.push(['create',...args]);
    throw new Error('sensitive SDK details');
  };
  await assert.rejects(new WorkspaceSandbox(client).execute(options),{code:'MODAL_EXEC_FAILED'});
  await setImmediate();
  assert.deepEqual(calls.at(-3),['reconcile','dv-agent-analysis',calls.find(call=>call[0]==='create')[3].name]);
  assert.deepEqual(calls.slice(-2),[['terminate'],['detach']]);
});

test('Modal times out without exporting and gives concurrent calls separate sandboxes',async()=>{
  const {calls,client,options,remote}=harness();
  const exec=remote.exec;
  remote.exec=async (...args)=>{
    const proc=await exec(...args);
    return {...proc,wait:()=>setTimeout(1200,0)};
  };
  const sandbox=new WorkspaceSandbox(client);
  const args={...options.args,timeoutMs:1000};
  const results=await Promise.all([sandbox.execute({...options,args}),sandbox.execute({...options,args})]);
  assert.ok(results.every(result=>result.timedOut&&result.effectState==='none'));
  const names=calls.filter(call=>call[0]==='create').map(call=>call[3].name);
  assert.equal(new Set(names).size,2);
  assert.equal(calls.filter(call=>call[0]==='terminate').length,2);
  assert.equal(calls.some(call=>call[0]==='publish'),false);
});

test('WorkspaceSandbox reconfigure toggles Modal availability cleanly',async()=>{
  const {client,options}=harness();
  const sandbox=new WorkspaceSandbox(client);
  assert.equal((await sandbox.status(options.signal)).available,true);
  sandbox.reconfigure({},false);
  assert.equal(sandbox.preparationStatus.available,false);
  assert.match(sandbox.preparationStatus.message,/关闭 Modal 沙箱/);
  assert.equal((await sandbox.status(options.signal)).available,false);
  await sandbox.initialize();
  sandbox.reconfigure({tokenId:'ak-test',tokenSecret:'as-test'},true);
  assert.notEqual(sandbox.preparationStatus?.message,'已在 AI 设置中关闭 Modal 沙箱，如需使用请先开启。');
});

function extensionHarness(){
  const fixture=harness();
  const {client,calls}=fixture;
  const images=new Map();
  const base={id:'base',dockerfileCommands:commands=>({build:async()=>{
    calls.push(['extension-build',commands]);
    const image={id:'extended-'+calls.length,publish:async name=>{calls.push(['extension-tag',name]);images.set(name,image);}};
    return image;
  }})};
  client.images.fromName=async name=>{
    calls.push(['image',name]);
    if(!name.includes('-ext-'))return base;
    if(!images.has(name))throw new NotFoundError('missing extension');
    return images.get(name);
  };
  return {...fixture,base};
}

test('Modal normalizes dependency combinations and reuses extension images',async()=>{
  const {calls,client,options}=extensionHarness();
  const sandbox=new WorkspaceSandbox(client);
  const execute=packages=>sandbox.execute({...options,args:{...options.args,packages}});
  await Promise.all([execute(['pint==0.24','arrow']),execute(['ARROW','Pint==0.24','arrow'])]);
  await execute(['arrow','pint==0.24']);
  await execute(['arrow']);
  assert.equal(calls.filter(c=>c[0]==='extension-build').length,2);
  assert.equal(new Set(calls.filter(c=>c[0]==='extension-tag').map(c=>c[1])).size,2);
  const images=calls.filter(c=>c[0]==='create').map(c=>c[2]);
  assert.equal(images[0],images[1]);
  assert.equal(images[1],images[2]);
  assert.notEqual(images[2],images[3]);
  assert.ok(calls.findIndex(c=>c[0]==='authorize')<calls.findIndex(c=>c[0]==='extension-build'));
});

test('Modal rejects invalid dependency requests and denied or cancelled extension execution',async()=>{
  const {calls,client,options}=extensionHarness();
  const sandbox=new WorkspaceSandbox(client);
  const args={...options.args,packages:['demo']};
  await assert.rejects(sandbox.execute({...options,args:{...args,packages:['demo; echo unsafe']}}),/PyPI/);
  assert.equal(calls.length,0);
  await assert.rejects(sandbox.execute({...options,args,authorize:async()=>{throw new Error('denied');}}),/denied/);
  const abort=new AbortController();
  await assert.rejects(sandbox.execute({...options,args,signal:abort.signal,authorize:async()=>abort.abort()}),{name:'AbortError'});
  assert.equal(calls.some(c=>c[0]==='extension-build'||c[0]==='create'||c[0]==='read'),false);
});

test('Modal extension build failure can retry without uploading inputs',async()=>{
  const {calls,client,options,base}=extensionHarness();
  const sandbox=new WorkspaceSandbox(client);
  const args={...options.args,packages:['demo']};
  const commands=base.dockerfileCommands;
  base.dockerfileCommands=()=>({build:async()=>{throw new Error('SDK details');}});
  await assert.rejects(sandbox.execute({...options,args}),{code:'MODAL_IMAGE_PREP_FAILED'});
  assert.equal(calls.some(c=>c[0]==='read'||c[0]==='create'||c[0]==='publish'),false);
  base.dockerfileCommands=commands;
  assert.equal((await sandbox.execute({...options,args})).ok,true);
});


test('Modal cancelling during an extension build never creates a sandbox or exports results',async()=>{
  const {calls,client,options,base}=extensionHarness();
  const abort=new AbortController();
  const started=Promise.withResolvers();
  const finish=Promise.withResolvers();
  base.dockerfileCommands=()=>({build:async()=>{started.resolve();return finish.promise;}});
  const sandbox=new WorkspaceSandbox(client);
  const pending=sandbox.execute({...options,signal:abort.signal,args:{...options.args,packages:['demo']}});
  await started.promise;
  abort.abort();
  await assert.rejects(pending,{name:'AbortError'});
  finish.resolve({publish:async()=>{}});
  await setImmediate();
  assert.equal(calls.some(c=>c[0]==='read'||c[0]==='create'||c[0]==='publish'),false);
});
