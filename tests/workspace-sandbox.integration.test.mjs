import test from 'node:test';
import assert from 'node:assert/strict';
import {createWorkspaceSandbox,takeModalCredentials} from '../dist/desktop/workspace-exec.js';

test('Modal analysis isolates inputs and networking and exports verified files', {
  skip:process.env.DV_AGENT_TEST_MODAL!=='1',
  timeout:15*60_000,
},async()=>{
  const credentials=takeModalCredentials({...process.env},new Map());
  assert.ok(credentials.tokenId&&credentials.tokenSecret,'Configure rotated Modal credentials for this test');
  const sandbox=createWorkspaceSandbox(credentials);
  await sandbox.initialize();
  const signal=new AbortController().signal;
  assert.deepEqual(await sandbox.status(signal),{available:true,message:'Modal 分析环境已就绪'});
  const options={signal,authorize:async()=>{},
    readInput:async()=>Buffer.from('value\n3\n7\n'),
    publish:async(name,value)=>({name,value})};
  const code=String.raw`import os, socket, pandas as pd, matplotlib, openpyxl
assert os.getuid() != 0
assert "MODAL_TOKEN_ID" not in os.environ and "MODAL_TOKEN_SECRET" not in os.environ
try:
    open("/inputs/forbidden", "w")
except OSError:
    pass
else:
    raise AssertionError("inputs are writable")
with socket.socket() as sock:
    sock.settimeout(1)
    try:
        sock.connect(("1.1.1.1", 443))
    except OSError:
        pass
    else:
        raise AssertionError("network is available")
data = pd.read_csv("/inputs/source.csv")
open("result.csv", "w").write(f"total\n{data.value.sum()}\n")
data.to_excel("result.xlsx", index=False)
print("analysis-ok")
`;
  const result=await sandbox.execute({...options,args:{
    code,inputs:[{artifact:'source.csv',name:'source.csv'}],outputs:['result.csv','result.xlsx'],timeoutMs:120_000,
  }});
  assert.equal(result.ok,true,JSON.stringify(result));
  assert.match(result.stdout,/analysis-ok/);
  assert.deepEqual(result.artifacts.map(file=>file.name),['result.csv','result.xlsx']);
  assert.equal(result.artifacts[0].value.toString(),'total\n10\n');
  assert.equal(result.artifacts[1].value.subarray(0,4).toString('hex'),'504b0304');
  await assert.rejects(sandbox.execute({...options,args:{
    code:'import os; os.symlink("/etc/passwd", "leak.csv")',outputs:['leak.csv'],timeoutMs:120_000,
  }}),/无法导出/);
  const timeout=await sandbox.execute({...options,args:{code:'import time; time.sleep(5)',timeoutMs:2000}});
  assert.equal(timeout.timedOut,true);
  assert.equal(timeout.effectState,'none');
});
