const {app,BrowserWindow}=require('electron');
const assert=require('node:assert/strict');
const {writeFile,mkdir}=require('node:fs/promises');
const path=require('node:path');
const {pathToFileURL}=require('node:url');
if(!process.env.DV_AGENT_DATA_DIR)throw new Error('Use scripts/run-smoke.mjs --ask-user');
app.setPath('userData',process.env.DV_AGENT_DATA_DIR);
app.disableHardwareAcceleration();
const deadline=setTimeout(()=>app.exit(1),60000);
async function run(){
  await app.whenReady();
  const folder=process.env.DV_AGENT_DATA_DIR;
  await mkdir(folder,{recursive:true});
  const css=pathToFileURL(path.resolve('src/ui/style.css')).href;
  const moduleURL=pathToFileURL(path.resolve('src/ui/ask-user.js')).href;
  await writeFile(path.join(folder,'fixture.html'),`<!doctype html><html><head><meta charset="utf-8"><link rel="stylesheet" href="${css}"></head><body><div id="card" class="interaction-card is-ask-user"></div><script type="module">import * as ask from '${moduleURL}';window.ask=ask;</script></body></html>`);
  const win=new BrowserWindow({show:false,width:480,height:700,webPreferences:{contextIsolation:true,nodeIntegration:false,backgroundThrottling:false}});
  await win.loadFile(path.join(folder,'fixture.html'));
  const page=win.webContents;
  page.on('console-message',(_event,_level,message)=>console.log('renderer:',message));
  assert.equal(await page.executeJavaScript('Boolean(window.ask)'),true);
  const results=await page.executeJavaScript(`(async()=>{
    const {askUserHTML,isAnswerFilled,saveAnswer,submitAnswer}=window.ask;
    const card=document.getElementById('card');
    const check=(condition,message)=>{if(!condition)throw new Error(message);};
    const questions=[{id:'q1',question:'请确认上轮中断的未知操作 browser_eval 是否已经生效：'+('call_abc0123456789'.repeat(10)),options:[{id:'yes',label:'确认已生效（解除锁定，禁止自动重复提交）',description:'选项说明：'+('call_abc0123456789'.repeat(10))},{id:'no',label:'确认未生效（解除锁定，允许重新尝试）'},{id:'wait',label:'暂不解除／保持锁定'}]},{id:'q2',question:'补充说明',options:[]}];
    const wizard={id:'int1',step:0,questions,answers:questions.map(q=>({questionId:q.id,selectedIds:[],customText:''}))};
    const render=()=>card.innerHTML=askUserHTML(wizard);
    render();
    check(!card.querySelector('input:checked'),'must not preselect');
    const dimensions=[];
    for(const width of [320,400,480]){
      document.body.style.width=width+'px';
      for(const zoom of [1,2]){
        card.style.zoom=zoom;
        const question=card.querySelector('.interaction-question').getBoundingClientRect();
        const options=[...card.querySelectorAll('.interaction-opt')];
        check(options[0].getBoundingClientRect().top>=question.bottom,'options must follow question');
        check(options[0].clientWidth>=card.querySelector('.interaction-options').clientWidth-2,'full width options');
        check(card.scrollWidth<=card.clientWidth+1,'card overflow');
        for(const [index,el] of options.entries()){
          check(el.scrollWidth<=el.clientWidth+1,'option overflow');
          check(Math.abs(el.getBoundingClientRect().height/zoom-32)<=1,'compact single-row height');
          const label=el.querySelector('.interaction-opt-label');
          const desc=el.querySelector('.interaction-opt-desc');
          const option=questions[0].options[index];
          check(el.title===[option.label,option.description].filter(Boolean).join(String.fromCharCode(10)),'complete option tooltip');
          for(const copy of el.querySelectorAll('.interaction-opt-label,.interaction-opt-desc')){
            const style=getComputedStyle(copy);
            check(style.whiteSpace==='nowrap'&&style.textOverflow==='ellipsis','single-line ellipsis');
            check(copy.getBoundingClientRect().height<=parseFloat(style.lineHeight)*zoom+1,'text stays on one line');
          }
          if(desc){
            const a=label.getBoundingClientRect(),b=desc.getBoundingClientRect();
            check(b.left>=a.right&&Math.abs((a.top+a.bottom)-(b.top+b.bottom))<=2,'description beside label');
            check(desc.scrollWidth>desc.clientWidth,'long description truncated');
          }
        }
        dimensions.push({width,zoom});
      }
    }
    card.style.zoom=1;
    card.style.maxHeight='250px';
    check(card.querySelector('.interaction-body').scrollHeight>card.querySelector('.interaction-body').clientHeight,'body should scroll');
    check(card.querySelector('.interaction-actions').getBoundingClientRect().bottom<=card.getBoundingClientRect().bottom,'actions reachable');
    card.style.maxHeight='';
    card.querySelector('.interaction-opt').click();
    check(card.querySelector('input').checked,'whole row selects');
    card.querySelector('.interaction-custom').value='line one\\nline two';
    saveAnswer(card,wizard);
    check(isAnswerFilled(wizard.answers[0]),'answer filled');
    wizard.step=1;render();
    check(!card.querySelector('.interaction-options'),'text-only question');
    card.querySelector('textarea').value='custom';saveAnswer(card,wizard);
    wizard.step=0;render();
    check(card.querySelector('input').checked,'selection retained');
    check(card.querySelector('textarea').value==='line one\\nline two','multiline retained');
    const drafts=window.ask.createDrafts();
    const a={chatId:'a',runId:'ra',status:'waiting_user',pendingInteraction:{id:'ia'}};
    const b={chatId:'b',runId:'rb',status:'waiting_user',pendingInteraction:{id:'ib'}};
    const draft=drafts.get('p',a,questions);
    saveAnswer(card,draft);
    drafts.prune('p',[a,b]);
    check(!drafts.get('p',b,questions).answers[0].customText,'isolate chats');
    check(drafts.get('p',a,questions).answers[0].customText===wizard.answers[0].customText,'draft restored');
    drafts.prune('p',[b]);
    check(drafts.get('p',a,questions)!==draft,'release completed drafts');
    let calls=0,release;
    const first=submitAnswer(card,()=>{calls++;return new Promise(resolve=>release=resolve);},draft);
    await submitAnswer(card,()=>{calls++;},draft);
    check(calls===1&&card.querySelector('button').disabled,'duplicate blocked');
    release();await first;
    await submitAnswer(card,async()=>{throw new Error('offline');},wizard);
    check(!card.querySelector('.interaction-error').hidden,'error shown');
    check(!card.querySelector('button').disabled,'retry enabled');
    check(card.querySelector('textarea').value==='line one\\nline two','failure retains answer');
    await submitAnswer(card,async()=>{calls++;},wizard);
    await submitAnswer(card,async()=>{calls++;},wizard);
    check(calls===2&&wizard.accepted&&card.querySelector('[data-interaction-refresh]'),'accepted only syncs');
    wizard.questions[0].multiSelect=true;render();
    card.querySelectorAll('.interaction-opt')[1].click();saveAnswer(card,wizard);
    check(wizard.answers[0].selectedIds.length===2,'multi select');
    wizard.questions[0].allowCustom=false;render();check(!card.querySelector('textarea'),'allowCustom false');
    wizard.questions[0].question='<img src=x onerror=alert(1)>';render();check(!card.querySelector('img'),'escape question');
    window.preview=()=>{wizard.questions[0].question='请确认上轮中断的 browser_eval 操作是否已经生效。';wizard.questions[0].allowCustom=true;wizard.questions[0].multiSelect=false;wizard.answers[0]={selectedIds:[],customText:''};render();};
    return dimensions;
  })().catch(error=>{console.error(error.stack);throw error;})`);
  // Native keyboard traversal and text editing in the actual Chromium renderer.
  await page.executeJavaScript(`document.querySelector('input').focus()`);
  page.debugger.attach('1.3');
  await page.debugger.sendCommand('Input.dispatchKeyEvent',{type:'keyDown',key:' ',code:'Space',windowsVirtualKeyCode:32});
  await page.debugger.sendCommand('Input.dispatchKeyEvent',{type:'keyUp',key:' ',code:'Space',windowsVirtualKeyCode:32});
  assert.equal(await page.executeJavaScript(`document.querySelector('input').checked`),false);
  await page.executeJavaScript(`window.preview();document.querySelector('textarea').focus();`);
  await page.debugger.sendCommand('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter',windowsVirtualKeyCode:13,text:'\r'});
  await page.debugger.sendCommand('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter',windowsVirtualKeyCode:13});
  assert.equal(await page.executeJavaScript(`document.querySelector('textarea').value`),'\n');
  await page.executeJavaScript(`document.querySelector('input').focus()`);
  await page.debugger.sendCommand('Input.dispatchKeyEvent',{type:'keyDown',key:'ArrowDown',code:'ArrowDown',windowsVirtualKeyCode:40});
  await page.debugger.sendCommand('Input.dispatchKeyEvent',{type:'keyUp',key:'ArrowDown',code:'ArrowDown',windowsVirtualKeyCode:40});
  assert.equal(await page.executeJavaScript(`document.querySelectorAll('input')[1].checked`),true);
  await page.debugger.sendCommand('Input.dispatchKeyEvent',{type:'keyDown',key:'Tab',code:'Tab',windowsVirtualKeyCode:9});
  await page.debugger.sendCommand('Input.dispatchKeyEvent',{type:'keyUp',key:'Tab',code:'Tab',windowsVirtualKeyCode:9});
  assert.equal(await page.executeJavaScript(`document.activeElement.matches('textarea')`),true);
  page.debugger.detach();
  await page.executeJavaScript(`window.preview();document.body.style.width='400px';document.getElementById('card').style.maxHeight='';`);
  await page.executeJavaScript('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
  await page.capturePage().then(image=>writeFile('artifacts/ask-user-desktop.png',image.toPNG()));
  console.log('ask_user desktop smoke passed',JSON.stringify(results));
  win.destroy();clearTimeout(deadline);app.quit();
}
run().catch(error=>{console.error(error);clearTimeout(deadline);app.exit(1);});
