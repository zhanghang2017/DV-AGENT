// Deterministic integration scenarios. Run against a fresh build.
import {spawnSync} from 'node:child_process';
import {mkdirSync,writeFileSync} from 'node:fs';
import path from 'node:path';

const results=[];
function execute(program,args){
  const child=spawnSync(program,args,{encoding:'utf8',windowsHide:true,timeout:180000,
    env:{...process.env,PYTHONPATH:path.resolve('packages/ai'),PYTHONIOENCODING:'utf-8'}});
  const output=[child.stdout,child.stderr,child.error?.message].filter(Boolean).join('\n');
  if(child.status!==0)console.error(output.slice(-3000));
  return {output,ok:child.status===0};
}
const cases={
  'browser-eval':['timed-out execution','active cancellation','explicit tab evaluation','DevTools connections'],
  'browser-tools-phase1':['browser_read aggregates','browser_wait supports','browser_scroll supports'],
  'phase4a-confirmation-and-recovery':['critical authorization','same-page form field','handoff drains','hidden worker tab'],
  'artifact-actions-and-preview':['artifact revisions','file publication','ArtifactsStore.edit','renderCsvPreviewHTML and'],
  'host':['cross-origin redirect during browser_navigate','host research.lock','host permissionFor','host offloads','host tab.createIsolated'],
  'web-and-tab-isolation':['web batches','web_search and web_fetch','fetchWithAuthorizedRedirects','DesktopHost reuses'],
};
const names=Object.values(cases).flat();
const pattern=names.map(s=>s.replaceAll('.','\\.')).join('|');
const unit=execute(process.execPath,['--test','--test-reporter=tap','--test-name-pattern=^('+pattern+')',...Object.keys(cases).map(k=>'tests/'+k+'.test.mjs')]);
for(const name of names){
  const matches=unit.output.split(/\r?\n/).filter(line=>/^ok \d+ - /.test(line)&&line.replace(/^ok \d+ - /,'').startsWith(name)&&!line.includes('# SKIP'));
  results.push({name,passed:matches.length===1});
}
for(const name of ['test_concurrent_runs','test_reliability','test_research_approval_and_intent']){
  const {ok,output}=execute(path.resolve('.venv/Scripts/python.exe'),['-B','-m','unittest','packages.ai.tests.'+name]);
  results.push({name,passed:ok&&/Ran [1-9]\d* tests?/.test(output)&&!output.includes('skipped=')});
}
for(const name of ['eval','research','ask-user']){
  results.push({name,passed:execute(process.execPath,['scripts/run-smoke.mjs','--'+name]).ok});
}
const passed=results.filter(r=>r.passed).length;
const report={timestamp:new Date().toISOString(),passed,total:results.length,results};
mkdirSync('artifacts',{recursive:true});
writeFileSync('artifacts/agent-baseline.json',JSON.stringify(report,null,2));
console.log('Integration scenarios passed',passed,'/',results.length);
for(const row of results)if(!row.passed)console.error(row.name);
if(!unit.ok||passed!==results.length||results.length!==30)process.exitCode=1;
