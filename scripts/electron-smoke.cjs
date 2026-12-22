const {app,BrowserWindow,ipcMain,shell,clipboard,ClipboardItem,nativeImage}=require('electron');
const {createServer}=require('node:http');
const fs=require('node:fs/promises');
const {mkdirSync,writeFileSync}=require('node:fs');
const path=require('node:path');
const assert=require('node:assert/strict');
const {execFile}=require('node:child_process');
if(!process.env.DV_AGENT_DATA_DIR) throw new Error('Run through scripts/run-smoke.mjs to isolate test data');
app.setPath('userData',process.env.DV_AGENT_DATA_DIR);
app.disableHardwareAcceleration();
if(process.env.DV_AGENT_SMOKE_SCALE)app.commandLine.appendSwitch('force-device-scale-factor',process.env.DV_AGENT_SMOKE_SCALE);
const deadline=setTimeout(()=>{console.error('Desktop smoke timeout');app.exit(1);},90000);
let server;
const waitFor=async(fn)=>{for(let i=0;i<200;i++){if(await fn())return;await new Promise(r=>setTimeout(r,80));}throw new Error('Timed out waiting for desktop');};
let base,modelRequests=0,streamResponse,holdChatPage,holdBrowserRead,holdModelReply;
const slashSentModes=[];
let imageIds=[],failImageSend=false,clipboardBackup;
const restoreClipboard=async()=>{if(clipboardBackup){const saved=clipboardBackup;clipboardBackup=undefined;if(saved.length)await clipboard.write(saved);else clipboard.clear();}};
const streamPrompt='验证长回复滚动';
const truncatePrompt='验证流式回复截断';
const cancelPrompt='验证主动停止流式回复';
const streamChunk=content=>streamResponse.write('data: '+JSON.stringify({choices:[{delta:{content}}]})+'\n\n');
function holdNext(){
  let capture,release;
  const captured=new Promise(resolve=>{capture=resolve;});
  const released=new Promise(resolve=>{release=resolve;});
  return {captured,capture,release,released};
}
server=createServer(async(req,res)=>{
  if(req.url==='/slow'){res.writeHead(200,{'Content-Type':'text/html'});res.write('<title>Loading fixture</title>Loading');return;}
  if(req.url==='/v1/chat/completions'){
    assert.equal(req.headers.authorization,'Bearer fixture-secret-do-not-store-plain');
    let body='';for await(const chunk of req)body+=chunk;const data=JSON.parse(body);modelRequests++;
    if(process.argv.includes('--slash')){
      res.writeHead(200,{'Content-Type':'text/event-stream'});
      if(data.messages[0]?.content.includes('上下文压缩助手')){
        res.end('data: '+JSON.stringify({choices:[{delta:{content:'fixture manual summary'}}]})+'\n\ndata: [DONE]\n\n');
      }else{res.flushHeaders();streamResponse=res;}
      return;
    }
    if(process.argv.includes('--timeline')){
      assert.ok(data.messages.every(message=>!('reasoning' in message)&&!('reasoningStatus' in message)));
      res.writeHead(200,{'Content-Type':'text/event-stream'});res.flushHeaders();streamResponse=res;return;
    }
    if(process.argv.includes('--images')){
      const parts=data.messages.flatMap(message=>Array.isArray(message.content)?message.content:[]);
      const pictures=parts.filter(part=>part.type==='image_url');
      const send=delta=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta}]})+'\n\ndata: [DONE]\n\n');};
      assert.ok(data.messages.every(message=>!message.attachments));
      if(modelRequests<=2)assert.equal(pictures.length,5);
      if(modelRequests===1||modelRequests===3){
        if(modelRequests===3)assert.equal(pictures.length,0);
        send({tool_calls:[{index:0,id:'image-call-'+modelRequests,function:{name:'readImage',arguments:JSON.stringify({source:{type:'attachment',id:imageIds[0]}})}}]});
      }else{
        if(modelRequests===4)assert.equal(pictures.length,1);
        send({content:modelRequests===2?'image batch inspected':'historical image inspected'});
      }
      return;
    }
    if(process.argv.includes('--compact')&&data.messages[0]?.content.includes('上下文压缩助手')){
      res.writeHead(200,{'Content-Type':'text/event-stream'});
      res.end('data: '+JSON.stringify({choices:[{delta:{content:'fixture manual summary'}}]})+'\n\ndata: [DONE]\n\n');return;
    }
    if(process.argv.includes('--compact')){
      assert.ok(data.messages.some(message=>message.content?.includes('fixture manual summary')));
      assert.equal(data.messages.at(-1).content,'continue after compact');
      res.writeHead(200,{'Content-Type':'text/event-stream'});
      res.end('data: '+JSON.stringify({choices:[{delta:{content:'continued from saved summary'}}]})+'\n\ndata: [DONE]\n\n');return;
    }
    if([streamPrompt,truncatePrompt,cancelPrompt].includes(data.messages.at(-1)?.content)){
      res.writeHead(200,{'Content-Type':'text/event-stream'});res.flushHeaders();streamResponse=res;return;
    }
    const names=new Map(data.messages.flatMap(m=>m.tool_calls??[]).map(c=>[c.id,c.function.name]));
    const results=data.messages.filter(m=>m.role==='tool').map(m=>({id:m.tool_call_id,name:names.get(m.tool_call_id),value:JSON.parse(m.content.replace(/^<untrusted_page_content[^>]*>\n/,'').replace(/\n<\/untrusted_page_content>$/,''))}));
    const send=delta=>{res.writeHead(200,{'Content-Type':'text/event-stream'});res.end('data: '+JSON.stringify({choices:[{delta}]})+'\n\ndata: [DONE]\n\n');};
    const call=(name,args)=>send({tool_calls:[{index:0,id:'call-'+modelRequests,function:{name,arguments:JSON.stringify(args)}}]});
    const has=name=>results.some(r=>r.name===name);
    const reads=results.filter(r=>r.name==='browser_read');
    if(!(data.tools??[]).length&&!results.length){send({content:'fixture model ready'});return;}
    if(!reads.length)call('browser_read',{});
    else if(!has('plan_submit'))call('plan_submit',{summary:'输入名字、点击问候并核对结果',steps:['填写并提交问候']});
    else if(!has('browser_input'))call('browser_input',{ref:reads[0].value.elements.find(e=>e.tag==='input').ref,text:'Agent Browser'});
    else if(!has('browser_click'))call('browser_click',{ref:reads[0].value.elements.find(e=>e.tag==='button').ref});
    else if(reads.length===1)call('browser_read',{});
    else if(!has('todo_update'))call('todo_update',{todos:[{id:'1',title:'填写并提交问候',status:'done',result:'页面显示 Hello Agent Browser',references:[reads.at(-1).id]}]});
    else if(!has('verification_submit'))call('verification_submit',{passed:true,summary:'页面显示正确问候',references:[reads.at(-1).id]});
    else {
      assert.match(reads.at(-1).value.text,/Hello Agent Browser/);
      if(holdModelReply){
        const hold=holdModelReply;
        holdModelReply=null;
        hold.capture();
        await hold.released;
      }
      send({content:'已完成输入和点击，页面显示 **Hello Agent Browser**。'});
    }return;
  }
  res.setHeader('Content-Type','text/html; charset=utf-8');res.end('<title>Browser fixture</title><style>body{font:18px Segoe UI;padding:80px;color:#345d50;background:#f6faf8}input,button{font:inherit;padding:12px;border:1px solid #bacfc3;border-radius:8px;background:white}button{background:#387b62;color:white}</style><h1>Browser automation fixture</h1><p>Read, type, click. A real page controlled by the assistant.</p><input aria-label="Name"><button onclick="document.querySelector(\'output\').textContent=\'Hello \'+document.querySelector(\'input\').value">Greet</button><p><output></output></p>');
});
const listening=new Promise(resolve=>server.listen(0,'127.0.0.1',()=>{
  base='http://127.0.0.1:'+server.address().port;resolve();
}));
{
  const conversations=Array.from({length:61},(_,i)=>({id:'history-'+String(i).padStart(3,'0'),title:'History '+i,modelId:'',updated:i,messages:i===0?Array.from({length:205},(_,j)=>({role:'user',content:'history-message-'+j})):[],traces:i===0?Array.from({length:205},(_,j)=>({id:'trace-'+j,status:'done',name:'history-tool-'+j,detail:''})):[]}));
  const today=new Date();today.setHours(0,0,0,0);const yesterday=new Date(today);yesterday.setDate(yesterday.getDate()-1);
  if(process.argv.includes('--compact')||process.argv.includes('--slash'))conversations[1].messages=[{role:'user',content:'compact old request'},{role:'assistant',content:'compact old answer'},{role:'user',content:'compact latest request'}];
  conversations[60].title='你现在什么模型';conversations[60].updated=today.getTime();
  conversations[59].title='我的key为什么无法使用';conversations[59].updated=yesterday.getTime();
  const skillDirectory=path.join(app.getPath('userData'),'fixture-skill');
  mkdirSync(skillDirectory,{recursive:true});
  writeFileSync(path.join(skillDirectory,'SKILL.md'),'# Fixture skill');
  const skills=[{id:'fixture-skill',name:'Fixture skill',description:'Confirmation test',directory:skillDirectory,enabled:false}];
  writeFileSync(path.join(app.getPath('userData'),'browser-v2.json'),JSON.stringify({conversations,settings:{skills}}));
  writeFileSync(path.join(app.getPath('userData'),'models.json'),'[]');
  const register=ipcMain.handle.bind(ipcMain);
  ipcMain.handle=(channel,handler)=>{
    if(channel!=='app:invoke')return register(channel,handler);
    return register(channel,async(event,method,args)=>{
      if(process.argv.includes('--slash')&&method==='chat.send')slashSentModes.push(args.mode);
      if(method==='chat.send'&&failImageSend){failImageSend=false;throw new Error('fixture send failure');}
      const hold=method==='chat.get'&&holdChatPage?.id===args.id?holdChatPage:null;
      if(hold)holdChatPage=null;
      const result=await handler(event,method,args);
      if(hold){hold.capture(result);await hold.released;}
      return result;
    });
  };
  const {BrowserTools}=require('../dist/desktop/browser-tools.js');
  const run=BrowserTools.prototype.run;
  BrowserTools.prototype.run=async function(name,...args){
    if(name==='browser_read'&&holdBrowserRead){
      const hold=holdBrowserRead;
      holdBrowserRead=null;
      hold.capture();
      await hold.released;
    }
    return run.call(this,name,...args);
  };
  require('../dist/desktop/main.js');
}
app.whenReady().then(async()=>{
  await listening;
  await waitFor(()=>BrowserWindow.getAllWindows().length>0);const win=BrowserWindow.getAllWindows()[0];
  const evaluate=code=>win.webContents.executeJavaScript(code).catch(error=>{console.error('Renderer evaluation failed:',code);throw error;});
  win.webContents.on('console-message',event=>{if(event.level==='error')console.error('Renderer:',event.message);});
  await waitFor(()=>evaluate('!!window.agentBrowser && !!document.getElementById("ai-toggle")').catch(()=>false));
  win.webContents.setBackgroundThrottling(false);
  const screenshot=async file=>{try{await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true});await new Promise(r=>setTimeout(r,350));await fs.writeFile(file,(await win.webContents.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());}catch(error){throw new Error(`Screenshot failed: ${file}`,{cause:error});}};
  const invoke=(method,args={})=>evaluate(`window.agentBrowser.invoke(${JSON.stringify(method)},${JSON.stringify(args)})`);
  const typeDraft=value=>evaluate(`(()=>{const p=document.getElementById('prompt');p.focus();p.value=${JSON.stringify(value)};p.setSelectionRange(p.value.length,p.value.length);p.dispatchEvent(new Event('input'));})()`);
  const keyDraft=(key,extra={})=>evaluate(`document.getElementById('prompt').dispatchEvent(new KeyboardEvent('keydown',${JSON.stringify({key,cancelable:true,bubbles:true,...extra})}))`);
  const click=selector=>evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
  const phaseText=()=>evaluate('(()=>{const summaries=[...document.querySelectorAll(".work-step > summary span")];const live=summaries.find(node=>node.textContent.startsWith("Working for"));return live?.title??"";})()');
  await waitFor(async()=>{const s=await invoke('state');if(s.backend.status==='failed')throw new Error(s.backend.message);return s.backend.status==='ready';});
  assert.equal(await evaluate('typeof require'),'undefined');
  if(process.argv.includes('--slash')){
    await invoke('profile.create',{name:'Slash fixture'});
    await waitFor(()=>evaluate('!document.getElementById("profile-onboarding").open'));
    await invoke('model.save',{value:{name:'Slash fixture',baseURL:base+'/v1',model:'fixture',contextWindow:4096,key:'fixture-secret-do-not-store-plain'}});
    await invoke('navigate',{url:base+'/fixture'});
    await invoke('side',{open:true});await invoke('chat.select',{id:'history-001'});
    win.webContents.reload();
    await waitFor(()=>evaluate('document.getElementById("messages")?.textContent.includes("compact latest request")&&!document.getElementById("prompt").disabled').catch(()=>false));
    assert.equal(await evaluate('document.getElementById("chat-mode").hidden'),true);
    assert.equal(await evaluate('!!document.getElementById("mode-menu")'),false);
    await typeDraft('/');
    assert.deepEqual(await evaluate('[...document.querySelectorAll(".slash-category")].map(el=>el.textContent)'),['技能','指令','Mode']);
    assert.equal(await evaluate('document.querySelectorAll("#skill-options [role=option]").length'),5);
    assert.notEqual(await evaluate('document.getElementById("context-percent").textContent'),'0%');
    const compactLayout=()=>evaluate(`(()=>{
      const rows=[...document.querySelectorAll('#skill-options [role=option]')];
      const compact=rows.find(row=>row.dataset.kind==='command');
      const percent=document.getElementById('context-percent').textContent;
      return {singleLine:rows.every(row=>{const title=row.querySelector('.skill-option-title').getBoundingClientRect(),detail=row.querySelector('.skill-option-detail').getBoundingClientRect();return row.getBoundingClientRect().height===30&&Math.abs(title.top-detail.top)<2;}),
        noCommands:rows.every(row=>!row.textContent.includes('/')),noBadges:!document.querySelector('#skill-options .badge'),
        current:rows.filter(row=>row.querySelector('.skill-option-check svg')).length,
        percentMatches:compact.textContent.includes('已用 '+percent),
        fits:document.getElementById('skill-popup').getBoundingClientRect().right<=innerWidth&&rows.every(row=>row.scrollWidth<=row.clientWidth),
        tooltip:!!rows[0].title};
    })()`);
    assert.deepEqual(await compactLayout(),{singleLine:true,noCommands:true,noBadges:true,current:1,percentMatches:true,fits:true,tooltip:true});
    await screenshot('artifacts/slash-menu.png');
    await invoke('side.resize',{width:340,commit:true});
    await evaluate('document.documentElement.style.setProperty("--ai-panel-width","340px");new Promise(resolve=>requestAnimationFrame(resolve))');
    assert.deepEqual(await compactLayout(),{singleLine:true,noCommands:true,noBadges:true,current:1,percentMatches:true,fits:true,tooltip:true});
    await screenshot('artifacts/slash-menu-narrow.png');
    await invoke('side.resize',{width:480,commit:true});
    await evaluate('document.documentElement.style.setProperty("--ai-panel-width","480px")');
    await typeDraft('/plan');await keyDraft('Enter');
    assert.equal(await evaluate('document.getElementById("chat-mode").dataset.execMode'),'plan');
    assert.equal(await evaluate('document.getElementById("chat-mode").hidden'),false);
    assert.equal(modelRequests,0);
    await typeDraft('保留我的草稿');await click('#chat-mode');
    assert.equal(await evaluate('document.querySelectorAll("#skill-options [role=option]").length'),3);
    await screenshot('artifacts/slash-modes.png');
    await keyDraft('Enter');
    assert.equal(await evaluate('document.getElementById("prompt").value'),'保留我的草稿');
    assert.equal(await evaluate('document.getElementById("chat-mode").dataset.execMode'),'ask');
    await click('#chat-mode');await keyDraft('ArrowUp');await keyDraft('Tab');
    assert.equal(await evaluate('document.getElementById("chat-mode").hidden'),true);
    assert.equal(await evaluate('document.getElementById("prompt").value'),'保留我的草稿');
    await typeDraft('/fig');await keyDraft('Tab');
    await typeDraft('/plan');await keyDraft('Enter');
    assert.equal(await evaluate('document.getElementById("selected-skill-name").textContent'),'/figma');
    await click('#remove-selected-skill');
    win.webContents.reload();
    await waitFor(()=>evaluate('document.getElementById("chat-mode")?.dataset.execMode==="plan"&&!document.getElementById("chat-mode").hidden').catch(()=>false));
    await typeDraft('/ask');await keyDraft('Escape');await keyDraft('Enter');
    assert.equal(await evaluate('document.getElementById("chat-mode").dataset.execMode'),'ask');
    assert.equal(modelRequests,0);
    await typeDraft('Verify mode request');await keyDraft('Enter');await waitFor(()=>!!streamResponse);
    assert.deepEqual(slashSentModes,['ask']);
    await typeDraft('/mode');
    assert.equal(await evaluate('document.querySelectorAll("#skill-options [aria-disabled=true]").length'),3);
    await keyDraft('Enter');assert.deepEqual(slashSentModes,['ask']);
    await keyDraft('Escape');
    streamResponse.end('data: '+JSON.stringify({choices:[{delta:{content:'Mode checked'}}]})+'\n\ndata: [DONE]\n\n');
    await waitFor(async()=>!(await invoke('state')).running);
    await typeDraft('/craft');await keyDraft('Enter');
    assert.equal(await evaluate('document.getElementById("chat-mode").hidden'),true);
    await typeDraft('/comp');await keyDraft('Tab');
    await waitFor(async()=>(await invoke('chat.get',{id:'history-001'})).compact?.summary==='fixture manual summary');
    assert.deepEqual(slashSentModes,['ask']);
    assert.equal(modelRequests,2);
    console.log('Slash menu smoke passed: categories, keyboard, modes, draft/skill preservation, reload, busy guard, chat mode and compact execution.');
    clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();return;
  }
  const historyOverlay=owner=>owner.contentView.children.find(view=>view.getVisible()&&view.webContents?.getURL().includes('/history-confirmation.html'));
  const openHistoryOverlay=async owner=>{
    await waitFor(async()=>Boolean(await historyOverlay(owner)?.webContents.executeJavaScript('document.getElementById("history-delete").open')));
    return historyOverlay(owner);
  };
  if(process.argv.includes('--history-confirmation')){
    const invokeIn=(window,method,args={})=>window.webContents.executeJavaScript(`window.agentBrowser.invoke(${JSON.stringify(method)},${JSON.stringify(args)})`);
    const clickIn=(contents,selector)=>contents.executeJavaScript(`document.querySelector(${JSON.stringify(selector)}).click()`);
    const openHistory=async(window,id)=>{
      await clickIn(window.webContents,'#chat-history');
      await waitFor(()=>window.webContents.executeJavaScript(`!!document.querySelector('[data-history-menu="${id}"]')`));
    };
    const askDelete=async(window,id)=>{
      await clickIn(window.webContents,`[data-history-menu="${id}"]`);
      await clickIn(window.webContents,`[data-delete-chat="${id}"]`);
    };
    const clickDialogButton=(contents,selector)=>contents.executeJavaScript('(()=>{'+
      'const button=document.querySelector('+JSON.stringify(selector)+');'+
      'const rect=button.getBoundingClientRect();'+
      'const hit=document.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2);'+
      'if(!hit||!button.contains(hit))throw new Error("Confirmation button is obscured");'+
      'button.click();})()');

    win.show();
    win.focus();
    const firstProfile=await invoke('profile.create',{name:'First fixture'});
    const first=await invoke('chat.new');
    const second=await invoke('chat.new');
    await invoke('navigate',{url:base});
    await invoke('side',{open:true});
    await waitFor(()=>win.contentView.children.some(view=>view.getVisible()&&view.webContents?.getURL()===base+'/'));
    const originalTab=(await invoke('state')).active;
    await openHistory(win,first);
    await askDelete(win,first);
    const overlay=await openHistoryOverlay(win);
    assert.equal(win.contentView.children.at(-1),overlay);
    await assert.rejects(overlay.webContents.executeJavaScript("window.agentBrowser.invoke('chat.list')"),/Untrusted caller/);
    assert.equal(await overlay.webContents.executeJavaScript('document.activeElement.id'),'history-delete-cancel');
    win.setContentSize(1100,700);
    await waitFor(()=>overlay.getBounds().width===win.getContentSize()[0]);
    await invoke('tab.new',{url:base+'/#another'});
    await waitFor(()=>win.contentView.children.some(view=>view.getVisible()&&view.webContents?.getURL().endsWith('#another')));
    assert.equal(win.contentView.children.at(-1),overlay);
    await invoke('tab.select',{id:originalTab});
    await waitFor(()=>evaluate('document.getElementById("history").checkVisibility()'));
    let escapeHandled=false;
    overlay.webContents.emit('before-input-event',{preventDefault:()=>{escapeHandled=true;}},{type:'keyDown',key:'Escape'});
    assert.equal(escapeHandled,true);
    await waitFor(()=>!historyOverlay(win));
    assert.ok(await invoke('chat.get',{id:first}));
    await waitFor(()=>evaluate(`document.activeElement.dataset.historyMenu==='${first}'`));
    await invoke('side',{open:true});
    await askDelete(win,first);
    const next=await openHistoryOverlay(win);
    assert.equal(await next.webContents.executeJavaScript('document.getElementById("history-delete").getBoundingClientRect().left>0'),true);
    await clickDialogButton(next.webContents,'#history-delete-confirm');
    await waitFor(async()=>!(await invoke('chat.get',{id:first})));
    await waitFor(()=>evaluate('document.activeElement.id==="history-search"'));

    await click('#history-batch');
    await click('#history-select-all');
    await click('#history-delete-selected');
    await openHistoryOverlay(win);
    const secondProfile=await invoke('profile.create',{name:'Second fixture'});
    await waitFor(()=>!historyOverlay(win));
    assert.ok(await invoke('chat.get',{id:second}));
    const other=await invoke('chat.new');
    await invoke('profile.select',{id:firstProfile.id});
    await invoke('side',{open:true});
    await openHistory(win,second);
    await click('#history-batch');
    await evaluate('(()=>{const input=document.getElementById("history-search");input.value="no match in fixture";input.dispatchEvent(new Event("input"));})()');
    await waitFor(()=>evaluate('!document.querySelector("[data-toggle-chat]")&&!document.getElementById("history-delete-all").disabled'));
    await click('#history-delete-all');
    await clickDialogButton((await openHistoryOverlay(win)).webContents,'#history-delete-confirm');
    await waitFor(async()=>!(await invoke('chat.get',{id:second})));
    await invoke('profile.select',{id:secondProfile.id});
    assert.ok(await invoke('chat.get',{id:other}));

    await invoke('ai.float',{open:true});
    await waitFor(()=>BrowserWindow.getAllWindows().some(window=>window.webContents.getURL().includes('mode=ai-float')));
    const float=BrowserWindow.getAllWindows().find(window=>window.webContents.getURL().includes('mode=ai-float'));
    float.setContentSize(340,460);
    await openHistory(float,other);
    await askDelete(float,other);
    await waitFor(()=>float.webContents.executeJavaScript('document.getElementById("history-delete").open'));
    assert.ok(await float.webContents.executeJavaScript('Array.from(document.querySelectorAll("#history-delete button")).every(button=>{const r=button.getBoundingClientRect();return r.left>=0&&r.right<=innerWidth&&r.top>=0&&r.bottom<=innerHeight})'));
    await clickDialogButton(float.webContents,'#history-delete-cancel');
    await waitFor(()=>float.webContents.executeJavaScript('!document.getElementById("history-delete").open'));
    assert.ok(await invoke('chat.get',{id:other}));
    float.close();

    const openIncognito=async()=>{
      const existing=new Set(BrowserWindow.getAllWindows());
      await invoke('window.newIncognito');
      const find=()=>BrowserWindow.getAllWindows().find(window=>!existing.has(window)&&window.webContents.getURL().includes('incognito=1'));
      await waitFor(find);
      const window=find();
      await waitFor(()=>invokeIn(window,'state').then(state=>state.incognito).catch(()=>false));
      return window;
    };
    const incognito=await openIncognito();
    const memory=await invokeIn(incognito,'chat.new');
    const retained=await invokeIn(incognito,'chat.new');
    const privateSibling=await openIncognito();
    assert.deepEqual((await invokeIn(privateSibling,'chat.list')).items,[]);
    const siblingChat=await invokeIn(privateSibling,'chat.new');
    assert.deepEqual((await invokeIn(incognito,'chat.list')).items.map(chat=>chat.id).sort(),[memory,retained].sort());
    assert.equal(await invoke('chat.get',{id:memory}),null);
    assert.equal(await invoke('chat.get',{id:siblingChat}),null);

    incognito.show();
    incognito.focus();
    await invokeIn(incognito,'navigate',{url:base});
    await invokeIn(incognito,'side',{open:true});
    await openHistory(incognito,memory);
    await askDelete(incognito,memory);
    await clickDialogButton((await openHistoryOverlay(incognito)).webContents,'#history-delete-cancel');
    await waitFor(()=>!historyOverlay(incognito));
    assert.ok(await invokeIn(incognito,'chat.get',{id:memory}));
    await askDelete(incognito,memory);
    await clickDialogButton((await openHistoryOverlay(incognito)).webContents,'#history-delete-confirm');
    await waitFor(async()=>!(await invokeIn(incognito,'chat.get',{id:memory})));
    assert.ok(await invokeIn(incognito,'chat.get',{id:retained}));

    incognito.close();
    await waitFor(()=>incognito.isDestroyed());
    const reopened=await openIncognito();
    assert.deepEqual((await invokeIn(reopened,'chat.list')).items,[]);
    assert.ok(await invokeIn(privateSibling,'chat.get',{id:siblingChat}));
    assert.equal(await invoke('chat.get',{id:retained}),null);
    assert.ok(await invoke('chat.get',{id:other}));
    reopened.close();
    privateSibling.close();
    console.log('History confirmation smoke passed.');
    clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();return;
  }
  if(process.argv.includes('--timeline')){
    win.setContentSize(1280,900);
    await invoke('model.save',{value:{name:'Timeline fixture',baseURL:base+'/v1',model:'fixture',key:'fixture-secret-do-not-store-plain'}});
    await invoke('side',{open:true});
    const chatId=await invoke('chat.new');await invoke('chat.select',{id:chatId});win.webContents.reload();
    await waitFor(()=>evaluate('document.getElementById("send")?.dataset.phase==="empty"').catch(()=>false));
    const send=delta=>streamResponse.write('data: '+JSON.stringify({choices:[{delta}]})+'\n\n');
    const finish=()=>streamResponse.end('data: [DONE]\n\n');
    await typeDraft('演示思考、工具调用和最终回复');await keyDraft('Enter');await waitFor(()=>!!streamResponse);
    send({reasoning_content:'Inspect current tabs.'});
    await waitFor(()=>evaluate('document.querySelector(".reasoning-content")?.textContent.includes("Inspect")'));
    assert.equal(await evaluate('document.querySelector(".work-step").open'),false);
    assert.equal(await evaluate('document.querySelector(".reasoning-step").open'),false);
    assert.equal(await evaluate('document.querySelector(".reasoning-content").checkVisibility()'),false);
    await new Promise(resolve=>setTimeout(resolve,1100));
    await click('.work-step > summary');await click('.reasoning-step > summary');
    send({reasoning_content:'More reasoning.'});
    await waitFor(()=>evaluate('document.querySelector(".reasoning-content").textContent.includes("More")'));
    assert.equal(await evaluate('document.querySelector(".reasoning-step").open'),true);
    send({content:'Reading tabs.'});
    send({tool_calls:[{index:0,id:'timeline-a',type:'function',function:{name:'browser_tabs',arguments:'{}'}},{index:1,id:'timeline-b',type:'function',function:{name:'browser_tabs',arguments:'{}'}}]});
    const firstResponse=streamResponse;finish();
    await waitFor(()=>streamResponse!==firstResponse&&modelRequests===2);
    await waitFor(()=>evaluate('document.querySelectorAll(".work-content .trace").length===2'));
    assert.deepEqual(await evaluate('[...document.querySelectorAll(".work-content .trace")].map(node=>node.dataset.callId)'),['timeline-a','timeline-b']);
    await click('[data-call-id="timeline-a"] > summary');
    send({reasoning:'Summarize results.'});
    await waitFor(()=>evaluate('document.querySelectorAll(".reasoning-content")[1]?.textContent.includes("Summarize")'));
    send({content:'Final answer: tabs inspected.'});finish();
    await waitFor(async()=>!(await invoke('state')).running);
    await waitFor(()=>evaluate('document.querySelector(".turn-answer")?.textContent.includes("Final answer")'));
    assert.equal(await evaluate('document.querySelectorAll(".work-step").length'),1);
    assert.equal(await evaluate('document.querySelector(".work-step").open'),true);
    assert.equal(await evaluate('document.querySelector("[data-call-id=timeline-a]").open'),true);
    assert.equal(await evaluate('document.querySelector(".reasoning-step").open'),true);
    assert.equal(await evaluate('document.querySelector(".turn-answer").textContent.trim()'),'Final answer: tabs inspected.');
    const page=await invoke('chat.get',{id:chatId});
    assert.equal(page.messages.items.filter(message=>message.reasoning).length,2);
    assert.ok(page.messages.items.find(message=>message.reasoning).reasoningElapsedMs>=1000);
    assert.ok(page.messages.items.every(message=>message.runId===page.turnRuns[0].runId));
    assert.equal(page.linkedTraces.length,2);
    await click('.work-step > summary');
    assert.equal(await evaluate('document.querySelector(".work-content").checkVisibility()'),false);
    assert.equal(await evaluate('document.querySelectorAll(".response-timing").length'),0);
    await waitFor(()=>evaluate('document.getElementById("send").dataset.phase==="empty"'));
    await screenshot('artifacts/assistant-timeline.png');
    win.webContents.reload();
    await waitFor(()=>evaluate('document.querySelectorAll(".work-content .trace").length===2').catch(()=>false));
    assert.equal(await evaluate('document.querySelector(".work-step").open'),false);
    assert.equal(await evaluate('document.querySelector(".work-content").checkVisibility()'),false);
    await click('.work-step > summary');
    assert.match(await evaluate('document.querySelector(".reasoning-step summary").textContent'),/^Thinking for [1-9]/);
    await screenshot('artifacts/assistant-timeline-expanded.png');
    await click('.work-step > summary');
    for(const mode of ['cancel','disconnect']){
      streamResponse=undefined;await typeDraft('Continue '+mode);await keyDraft('Enter');await waitFor(()=>!!streamResponse);
      send({reasoning_content:'Retained reasoning '+mode});
      await waitFor(()=>evaluate(`[...document.querySelectorAll('.reasoning-content')].at(-1)?.textContent.includes(${JSON.stringify(mode)})`));
      assert.equal(await evaluate('[...document.querySelectorAll(".work-step")].at(-1).open'),false);
      if(mode==='cancel')await click('#stop');else streamResponse.destroy();
      await waitFor(async()=>!(await invoke('state')).running);
      await waitFor(()=>evaluate(`[...document.querySelectorAll('.reasoning-step')].filter(node=>!node.hidden).at(-1)?.dataset.status===${JSON.stringify(mode==='cancel'?'cancelled':'failed')}`));
      assert.equal((await invoke('chat.get',{id:chatId})).messages.items.filter(message=>message.reasoning).at(-1).reasoning,'Retained reasoning '+mode);
    }
    streamResponse=undefined;await typeDraft('Long reasoning');await keyDraft('Enter');await waitFor(()=>!!streamResponse);
    send({reasoning_content:'Evidence checks.\n'.repeat(90)});
    await waitFor(()=>evaluate('[...document.querySelectorAll(".reasoning-content")].at(-1)?.textContent.length>100'));
    await evaluate('[...document.querySelectorAll(".work-step > summary")].at(-1).click();[...document.querySelectorAll(".reasoning-step")].filter(n=>!n.hidden).at(-1).firstElementChild.click()');
    await evaluate('document.getElementById("messages").scrollTop=40');
    await new Promise(resolve=>setTimeout(resolve,100));
    send({reasoning_content:'More reasoning.'});
    await waitFor(()=>evaluate('[...document.querySelectorAll(".reasoning-content")].at(-1).textContent.includes("More")'));
    assert.equal(await evaluate('document.getElementById("messages").scrollTop'),40);
    send({content:'Long reasoning finished.'});finish();await waitFor(async()=>!(await invoke('state')).running);
    assert.ok(await evaluate('document.getElementById("messages").scrollWidth<=document.getElementById("messages").clientWidth'));
    console.log('Timeline smoke passed: collapsed task groups, nested reasoning timing, ordered tools, final answer, persistence, cancellation, failure and scrolling.');
    clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();return;
  }
  if(process.argv.includes('--settings')){
    await invoke('side',{open:true});
    await invoke('settings',{open:true});
    await click('[data-section="tools"]');
    await waitFor(()=>evaluate('!document.getElementById("section-tools").hidden && document.querySelectorAll(".tool-card").length===5'));
    for(const [width,height] of [[1366,768],[1280,720],[1024,768]]){
      win.setContentSize(width,height);
      await evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
      const layout=await evaluate(`(()=>{
        const page=document.getElementById('settings-page'),pager=document.getElementById('tools-pagination');
        return {width:innerWidth,height:innerHeight,scrollWidth:page.scrollWidth,clientWidth:page.clientWidth,
          scrollHeight:page.scrollHeight,clientHeight:page.clientHeight,pagerBottom:pager.getBoundingClientRect().bottom,
          assistantHidden:document.getElementById('ai-panel').hidden,entryHidden:document.getElementById('ai-toggle').hidden,
          side:document.body.classList.contains('side')};
      })()`);
      assert.ok(layout.scrollWidth<=layout.clientWidth,JSON.stringify(layout));
      // Comfortable card spacing may need a short vertical scroll at desktop heights.
      assert.ok(layout.scrollHeight-layout.clientHeight<=120,JSON.stringify(layout));
      await evaluate('document.getElementById("settings-page").scrollTop=document.getElementById("settings-page").scrollHeight');
      assert.ok(await evaluate('document.getElementById("tools-pagination").getBoundingClientRect().bottom<=innerHeight'));
      await evaluate('document.getElementById("settings-page").scrollTop=0');
      assert.equal(layout.assistantHidden,true);assert.equal(layout.entryHidden,true);assert.equal(layout.side,false);
      console.log('Comfortable settings layout:',JSON.stringify(layout));
    }
    await screenshot('artifacts/settings-compact.png');
    // Native summary behavior supports keyboard expansion and collapse.
    await evaluate('document.querySelector(".tool-description summary").focus()');
    win.webContents.sendInputEvent({type:'keyDown',keyCode:'Space'});win.webContents.sendInputEvent({type:'keyUp',keyCode:'Space'});
    await waitFor(()=>evaluate('document.querySelector(".tool-description").open'));
    await click('.tool-description summary');
    assert.equal(await evaluate('document.querySelector(".tool-description").open'),false);
    await evaluate('document.querySelector(".tool-limit-form input").value="42";document.querySelector(".tool-limit-form").requestSubmit()');
    await waitFor(async()=>Object.values((await invoke('state')).settings.toolLimits).includes(42));
    await evaluate('document.querySelector(".execution-limits").elements.minutes.value="12";document.querySelector(".execution-limits").requestSubmit()');
    await waitFor(async()=>(await invoke('state')).settings.executionLimits.maxActiveMs===720000);
    await click('#tools-next');assert.match(await evaluate('document.getElementById("tools-page-info").textContent'),/2 \/ /);
    await click('#tools-prev');
    await evaluate('document.getElementById("tools-search").value="no-matching-tool-fixture";document.getElementById("tools-search").dispatchEvent(new Event("input"))');
    assert.equal(await evaluate('document.querySelectorAll(".tool-card").length'),0);
    await evaluate('document.getElementById("tools-search").value="";document.getElementById("tools-search").dispatchEvent(new Event("input"))');
    await click('#tools-source');await click('[data-source="mcp"]');
    assert.equal(await evaluate('document.querySelectorAll(".tool-card").length'),0);
    await click('#tools-source');await click('[data-source="all"]');
    await click('#tools-page-size');await click('[data-page-size="20"]');
    assert.ok(await evaluate('document.getElementById("settings-page").scrollHeight>document.getElementById("settings-page").clientHeight'));
    await evaluate(`(async()=>{
      const {createToolsView}=await import('./tools-view.js');
      const view=createToolsView(document.getElementById('section-tools'));
      view.render(Array.from({length:6},(_,i)=>({name:'long_tool_name_'.repeat(30)+i,description:'Long description with layout details. '.repeat(100),sourceLabel:'Very long MCP source '.repeat(30),sourceType:'mcp'})),['Pending MCP fixture']);
    })()`);
    win.setContentSize(980,640);
    await evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
    assert.ok(await evaluate('document.getElementById("settings-page").scrollWidth<=document.getElementById("settings-page").clientWidth'));
    assert.equal(await evaluate('document.getElementById("tools-notice").hidden'),false);
    await click('.tool-description summary');
    assert.ok(await evaluate('document.querySelector(".tool-description p").getBoundingClientRect().height>100'));
    assert.ok(await evaluate('document.getElementById("settings-page").scrollHeight>document.getElementById("settings-page").clientHeight'));
    await click('.tool-description summary');
    for(const initial of [true,false]){
      await invoke('settings',{open:false});await invoke('side',{open:initial});await invoke('settings',{open:true});
      await invoke('side',{open:!initial}); // Hidden entry cannot change the remembered browser state.
      await invoke('settings',{open:false});
      await waitFor(()=>evaluate(`document.getElementById('ai-panel').hidden===${!initial} && !document.getElementById('ai-toggle').hidden`));
      assert.equal((await invoke('state')).side,initial);
      await invoke('settings',{open:true});
      await invoke('tab.select',{id:(await invoke('state')).active});
      await waitFor(()=>evaluate(`document.getElementById('settings-page').hidden && document.getElementById('ai-panel').hidden===${!initial}`));
    }
    console.log('Settings smoke passed: compact sizes, keyboard descriptions, saves, search, filters, pagination and assistant restoration');
    clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();return;
  }
  if(process.argv.includes('--images')){
    await invoke('model.save',{value:{name:'Image fixture',baseURL:base+'/v1',model:'fixture',key:'fixture-secret-do-not-store-plain'}});
    await invoke('side',{open:true});
    const chatId=await invoke('chat.new');await invoke('chat.select',{id:chatId});win.webContents.reload();
    await waitFor(()=>evaluate('document.getElementById("image-attachments")&&!document.getElementById("prompt").disabled').catch(()=>false));
    // Exercise the system clipboard path, then multiple File items in a mixed paste.
    const png=nativeImage.createFromBitmap(Buffer.from([0,0,255,255]),{width:1,height:1}).toPNG().toString('base64');
    clipboardBackup=await Promise.all((await clipboard.read()).map(async item=>new ClipboardItem(Object.fromEntries(await Promise.all(item.types.map(async type=>[type,await item.getType(type)]))))));
    await clipboard.write([new ClipboardItem({'image/png':new Blob([Buffer.from(png,'base64')],{type:'image/png'})})]);
    win.show();win.moveTop?.();win.focus();win.webContents.focus();
    await evaluate(`document.getElementById('prompt').addEventListener('paste',e=>{window.imagePasteDiagnostic={types:[...e.clipboardData.types],files:[...e.clipboardData.files].map(f=>({name:f.name,size:f.size,type:f.type}))};},{once:true});document.getElementById('prompt').focus();new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))`);
    assert.equal(await clipboard.has('image/png'),true);
    const point=await evaluate(`(()=>{const r=document.getElementById('prompt').getBoundingClientRect();return {x:Math.round(r.x+20),y:Math.round(r.y+20)};})()`);
    win.webContents.sendInputEvent({type:'mouseDown',...point,button:'left',clickCount:1});win.webContents.sendInputEvent({type:'mouseUp',...point,button:'left',clickCount:1});
    await waitFor(async()=>{win.webContents.focus();return evaluate('document.getElementById("prompt").focus();document.activeElement.id==="prompt"');});
    win.webContents.paste();
    await waitFor(()=>evaluate('document.querySelectorAll("#image-attachments .image-attachment").length===1')).catch(async error=>{console.error('Image paste diagnostic',await evaluate('({paste:window.imagePasteDiagnostic,toast:document.getElementById("toast").textContent,pending:document.getElementById("image-attachments").textContent})'));throw error;});
    const paste=async(count,text='')=>evaluate(`(()=>{const dt=new DataTransfer();const bytes=Uint8Array.from(atob(${JSON.stringify(png)}),c=>c.charCodeAt(0));for(let i=0;i<${count};i++)dt.items.add(new File([bytes],'paste-'+i+'.png',{type:'image/png'}));dt.setData('text/plain',${JSON.stringify(text)});document.getElementById('prompt').dispatchEvent(new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true}));})()`);
    await paste(4,'mixed caption');
    await waitFor(()=>evaluate('document.querySelectorAll("#image-attachments .image-attachment").length===5&&!document.getElementById("send").disabled'));
    assert.equal(await evaluate('document.getElementById("prompt").value'),'mixed caption');
    await paste(1);assert.equal(await evaluate('document.querySelectorAll("#image-attachments .image-attachment").length'),5);
    await click('#image-attachments .image-attachment>button');
    await waitFor(()=>evaluate('document.querySelector(".image-preview").open'));await click('.image-preview>button');
    // Send only pictures; fail once at validation to verify the draft remains.
    await typeDraft('');
    // IDs are available in the staged metadata sidecars, never in image binary logs.
    const imageRoot=path.join(app.getPath('userData'),'chat-images');
    const folders=await fs.readdir(imageRoot);
    const staged=(await Promise.all((await fs.readdir(path.join(imageRoot,folders[0]))).filter(file=>file.endsWith('.json')).map(async file=>JSON.parse(await fs.readFile(path.join(imageRoot,folders[0],file),'utf8')))));
    imageIds=staged.map(image=>image.id);assert.equal(imageIds.length,5);
    failImageSend=true;await keyDraft('Enter');
    await waitFor(()=>evaluate('document.getElementById("toast").textContent.includes("fixture send failure")&&!document.getElementById("send").disabled'));
    assert.equal(await evaluate('document.querySelectorAll("#image-attachments .image-attachment").length'),5);assert.equal(modelRequests,0);
    await keyDraft('Enter');
    await waitFor(async()=>!(await invoke('state')).running&&await evaluate('document.getElementById("messages").textContent.includes("image batch inspected")'));
    assert.equal(modelRequests,2);
    let page=await invoke('chat.get',{id:chatId});assert.equal(page.messages.items[0].content,'');assert.equal(page.messages.items[0].attachments.length,5);
    assert.equal(await evaluate('document.querySelectorAll("#image-attachments .image-attachment").length'),0);
    assert.equal(await evaluate('document.querySelectorAll(".message-images img").length'),5);
    assert.ok(!JSON.stringify(page).includes('base64'));
    win.webContents.reload();
    await waitFor(()=>evaluate('document.querySelectorAll(".message-images img").length===5&&!document.getElementById("prompt").disabled').catch(()=>false));
    await typeDraft('look at the earlier image again');await keyDraft('Enter');
    await waitFor(async()=>!(await invoke('state')).running&&await evaluate('document.getElementById("messages").textContent.includes("historical image inspected")'));
    assert.equal(modelRequests,4);
    // Real Chromium decode: JPEG, GIF first frame, WebP and proportional downsize.
    const jpeg=nativeImage.createFromBuffer(Buffer.from(png,'base64')).toJPEG(90).toString('base64');
    const gif='R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
    for(const [name,data] of [['jpeg',jpeg],['gif',gif]])assert.equal((await invoke('image.stage',{chatId,data,name})).width,1);
    const webp=await evaluate(`(()=>{const c=document.createElement('canvas');c.width=2;c.height=1;return c.toDataURL('image/webp').split(',')[1];})()`);
    assert.equal((await invoke('image.stage',{chatId,data:webp,name:'webp'})).mimeType,'image/webp');
    const wide=await evaluate(`(()=>{const c=document.createElement('canvas');c.width=4096;c.height=64;return c.toDataURL('image/png').split(',')[1];})()`);
    const scaled=await invoke('image.stage',{chatId,data:wide,name:'wide'});assert.equal(scaled.width,4096);assert.equal(scaled.modelWidth,2048);assert.equal(scaled.modelHeight,32);
    const thumb=await invoke('image.preview',{chatId,id:scaled.id}),large=await invoke('image.preview',{chatId,id:scaled.id,fullSize:true});
    assert.equal(nativeImage.createFromDataURL(thumb.url).getSize().width,320);assert.equal(nativeImage.createFromDataURL(large.url).getSize().width,2048);
    await invoke('chat.remove',{id:chatId});assert.deepEqual(await fs.readdir(imageRoot),[]);
    await restoreClipboard();
    console.log('Image smoke passed: native paste, mixed multi-image paste, preview, pure-image send, vision requests, readImage, reload, all formats, resize and deletion');
    clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();return;
  }
  if(process.argv.includes('--compact')){
    await invoke('model.save',{value:{name:'Compact fixture',baseURL:base+'/v1',model:'fixture',key:'fixture-secret-do-not-store-plain'}});
    await invoke('side',{open:true});
    await invoke('chat.select',{id:'history-000'});
    win.webContents.reload();
    await waitFor(()=>evaluate('document.getElementById("messages")?.textContent.includes("history-message-204")&&!document.getElementById("compact-context")?.disabled').catch(()=>false));
    const before=await invoke('chat.get',{id:'history-000'});
    await click('#compact-context');
    await waitFor(async()=>(await invoke('chat.get',{id:'history-000'})).compact?.summary==='fixture manual summary');
    const after=await invoke('chat.get',{id:'history-000'});
    assert.deepEqual(after.messages,before.messages);assert.deepEqual(after.traces,before.traces);
    await invoke('chat.select',{id:'history-001'});
    win.webContents.reload();
    await waitFor(()=>evaluate('document.getElementById("messages")?.textContent.includes("compact latest request")&&!document.getElementById("compact-context")?.disabled').catch(()=>false));
    await typeDraft('/compact');await keyDraft('Enter');
    await waitFor(async()=>(await invoke('chat.get',{id:'history-001'})).compact?.summary==='fixture manual summary');
    assert.equal((await invoke('chat.get',{id:'history-001'})).messages.items.length,3);
    assert.equal(modelRequests,2);
    await waitFor(()=>evaluate('document.getElementById("prompt").value===""'));
    await typeDraft('continue after compact');await keyDraft('Enter');
    await waitFor(async()=>!(await invoke('state')).running&&await evaluate('document.getElementById("messages").textContent.includes("continued from saved summary")'));
    assert.equal(modelRequests,3);
    assert.equal((await invoke('chat.get',{id:'history-001'})).messages.items.length,5);
    win.webContents.reload();
    await waitFor(()=>evaluate('document.getElementById("context-meter")?.title.includes("已压缩")').catch(()=>false));
    assert.equal((await invoke('chat.get',{id:'history-001'})).compact.upto,2);
    console.log('Manual compaction smoke passed: button, /compact, original history, summary persistence, renderer reload');
    clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();return;
  }
  if(process.argv.includes('--timing')){
    await invoke('model.save',{value:{name:'Timing fixture',baseURL:base+'/v1',model:'fixture',key:'fixture-secret-do-not-store-plain'}});
    await invoke('side',{open:true});await invoke('navigate',{url:base});
    const read=holdBrowserRead=holdNext();
    await typeDraft('Exercise browser tools');await keyDraft('Enter');await read.captured;
    await waitFor(()=>evaluate('document.querySelector(".work-step summary")?.textContent.startsWith("Working for")'));
    const activeBefore=(await invoke('state')).running.timing.elapsedMs;
    await new Promise(resolve=>setTimeout(resolve,1200));
    assert.ok((await invoke('state')).running.timing.elapsedMs>=activeBefore+1000);
    read.release();
    await waitFor(async()=>(await invoke('state')).running?.status==='waiting_permission');
    const paused=(await invoke('state')).running.timing.elapsedMs;
    await new Promise(resolve=>setTimeout(resolve,1400));
    assert.equal((await invoke('state')).running.timing.elapsedMs,paused);
    assert.equal(await evaluate('document.getElementById("permission").hidden'),false);
    await click('[data-permit=session]');
    await waitFor(async()=>!(await invoke('state')).running);
    await waitFor(()=>evaluate('document.querySelector(".turn-answer")?.textContent.includes("Hello Agent Browser")'));
    const firstLabel=await evaluate('document.querySelector(".work-step summary").textContent');
    assert.match(firstLabel,/^Worked for /);
    assert.equal(await evaluate('document.querySelector(".work-step").open'),false);
    const chatId=(await invoke('state')).activeChat;
    const firstPage=await invoke('chat.get',{id:chatId});
    assert.ok(firstPage.turnRuns[0].timing.elapsedMs>=1000);
    await typeDraft(streamPrompt);await keyDraft('Enter');await waitFor(()=>!!streamResponse);
    streamChunk('Long answer.\n'+'Keep body and scroll stable.\n'.repeat(70));
    await waitFor(()=>evaluate('document.querySelectorAll(".assistant-turn").length===2&&[...document.querySelectorAll(".turn-answer")].at(-1).textContent.includes("Long answer")'));
    await evaluate('window.__timingBody=[...document.querySelectorAll(".turn-answer .message-body")].at(-1).firstElementChild;document.getElementById("messages").scrollTop=40');
    await new Promise(resolve=>setTimeout(resolve,100));
    const scrollTop=await evaluate('document.getElementById("messages").scrollTop');
    await new Promise(resolve=>setTimeout(resolve,1200));
    assert.equal(await evaluate('window.__timingBody===[...document.querySelectorAll(".turn-answer .message-body")].at(-1).firstElementChild'),true);
    assert.equal(await evaluate('document.getElementById("messages").scrollTop'),scrollTop);
    streamResponse.end('data: [DONE]\n\n');
    await waitFor(async()=>!(await invoke('state')).running);
    await waitFor(()=>evaluate('[...document.querySelectorAll(".work-step > summary")].every(n=>n.textContent.startsWith("Worked for"))'));
    const labels=await evaluate('[...document.querySelectorAll(".work-step > summary")].map(node=>node.textContent)');
    assert.equal(labels[0],firstLabel);
    win.webContents.reload();
    await waitFor(()=>evaluate('document.querySelectorAll(".assistant-turn").length===2').catch(()=>false));
    assert.deepEqual(await evaluate('[...document.querySelectorAll(".work-step > summary")].map(node=>node.textContent)'),labels);
    console.log('Response timing smoke passed: Working/Worked, permission pause, consecutive turns, stable body/scroll and history reload');
    clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();return;
  }
  if(process.argv.includes('--streaming')){
    await invoke('model.save',{value:{name:'Local test model',baseURL:base+'/v1',model:'fixture',key:'fixture-secret-do-not-store-plain'}});
    await invoke('side',{open:true});
    await invoke('navigate',{url:base});
    await waitFor(()=>evaluate('!document.getElementById("ai-panel").hidden'));
    const setupRead=holdBrowserRead=holdNext();
    await typeDraft('输入名字并点击问候');await keyDraft('Enter');
    await verifyToolPhases(setupRead);
    await approveAndVerifyToolCompletion();
    await waitFor(async()=>!(await invoke('state')).running&&await evaluate('document.querySelector(".message-list").textContent.includes("Hello Agent Browser")'));
    await verifyStreaming((await invoke('state')).activeChat);
    assert.equal(modelRequests,11);
    console.log('Desktop streaming smoke passed: tool result disclosure, scroll, stale snapshots, task phases, truncation and cancellation.');
    clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();return;
  }
  // Exercise native window events as well as clicks inside SVG geometry.
  await fs.mkdir('artifacts',{recursive:true});
  const scale=process.env.DV_AGENT_SMOKE_SCALE==='1.5'?'150':'100';
  if(process.env.DV_AGENT_TOOLBAR_SMOKE_ONLY){
    win.showInactive();
    await waitFor(()=>evaluate('!!document.querySelector("#settings-toggle [data-icon-name=moreVertical]")'));
    assert.equal(await evaluate('document.getElementById("downloads-picker").hidden'),false);
    assert.deepEqual(await evaluate('["downloads-toggle","settings-toggle"].map(id=>{const e=document.getElementById(id),s=getComputedStyle(e),svg=e.querySelector(".svg-icon");return [e.offsetWidth,e.offsetHeight,getComputedStyle(svg).width,s.color];})'),[[32,32,'18px','rgb(75, 79, 82)'],[32,32,'18px','rgb(75, 79, 82)']]);
    await screenshot('artifacts/browser-toolbar.png');
    await evaluate('document.getElementById("downloads-toggle").click()');
    await waitFor(async()=>(await invoke('state')).downloadsOpen);
    const overlay=win.contentView.children.find(view=>view.webContents?.getURL().endsWith('downloads.html'));
    await waitFor(()=>overlay.webContents.executeJavaScript('document.querySelector(".download-empty")?.textContent==="暂无下载记录"'));
    await evaluate('document.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",bubbles:true}))');
    await waitFor(async()=>!(await invoke('state')).downloadsOpen);
    assert.equal(await evaluate('document.activeElement.id'),'downloads-toggle');
    await evaluate('document.getElementById("settings-toggle").click()');
    await waitFor(async()=>(await invoke('state')).settingsOpen);
    await waitFor(()=>evaluate('!document.getElementById("settings-page").hidden'));
    await evaluate('document.getElementById("settings-toggle").click()');
    await waitFor(async()=>!(await invoke('state')).settingsOpen);
    await invoke('download.clear');
    assert.equal(await evaluate('document.getElementById("downloads-picker").hidden'),false);
    console.log('Toolbar desktop smoke passed: icon sizes, persistent download entry, empty menu, Escape focus and settings toggle.');
    clearTimeout(deadline);server.close();app.exit(0);return;
  }
  if(!process.env.DV_AGENT_CREDENTIAL_SMOKE_ONLY){
  const windowIcon=()=>evaluate('document.querySelector("[data-window=maximize] svg").dataset.iconName');
  win.showInactive();await waitFor(()=>evaluate('!!document.querySelector("[data-window=maximize] svg")'));
  assert.equal((await invoke('state')).window.maximized,false);assert.equal(await windowIcon(),'maximize');
  const normal=win.getBounds();await screenshot(`artifacts/icons-window-${scale}.png`);
  await evaluate('document.querySelector("[data-window=maximize] svg rect").dispatchEvent(new MouseEvent("click",{bubbles:true}))');
  await waitFor(async()=>win.isMaximized()&&await windowIcon()==='restore');
  assert.equal((await invoke('state')).window.maximized,true);
  assert.equal(await evaluate('document.querySelector("[data-window=maximize]").getAttribute("aria-label")'),'还原');
  await screenshot(`artifacts/icons-maximized-${scale}.png`);
  await evaluate('document.querySelector("[data-window=maximize]").click()');
  await waitFor(async()=>!win.isMaximized()&&await windowIcon()==='maximize');
  assert.deepEqual(win.getBounds(),normal);
  if(process.platform==='win32'){
    const handle=win.getNativeWindowHandle(),hwnd=(handle.length===8?handle.readBigUInt64LE():BigInt(handle.readUInt32LE())).toString();
    const doubleClickCaption=()=>new Promise((resolve,reject)=>execFile('powershell.exe',['-NoProfile','-NonInteractive','-Command',`Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices; public static class CaptionSmoke { [DllImport("user32.dll")] public static extern IntPtr SendMessageW(IntPtr h, uint m, IntPtr w, IntPtr l); }'; [CaptionSmoke]::SendMessageW([IntPtr]::new([long]${hwnd}),0xA3,[IntPtr]::new(2),[IntPtr]::Zero) | Out-Null`],{windowsHide:true,timeout:10000},error=>error?reject(error):resolve()));
    await doubleClickCaption();await waitFor(async()=>win.isMaximized()&&await windowIcon()==='restore');
    await doubleClickCaption();await waitFor(async()=>!win.isMaximized()&&await windowIcon()==='maximize');
  }
  win.maximize();await waitFor(async()=>await windowIcon()==='restore');
  win.minimize();await waitFor(()=>win.isMinimized());win.restore();
  await waitFor(()=>!win.isMinimized());
  await waitFor(async()=>await windowIcon()===(win.isMaximized()?'restore':'maximize'));
  win.unmaximize();await waitFor(async()=>await windowIcon()==='maximize');
  for(let i=0;i<2;i++){await invoke('window',{action:'maximize'});await waitFor(async()=>await windowIcon()==='restore');await invoke('window',{action:'maximize'});await waitFor(async()=>await windowIcon()==='maximize');}
  assert.equal(await evaluate('getComputedStyle(document.querySelector("[data-window=maximize] svg")).pointerEvents'),'none');
  assert.equal(await evaluate('getComputedStyle(document.querySelector("[data-window=maximize]")).webkitAppRegion'),'no-drag');
  assert.equal(await evaluate('document.querySelectorAll("[data-icon]").length'),0);
  if(scale==='100')win.hide();
  }else win.showInactive();
  await invoke('side',{open:true});await invoke('settings',{open:true});
  await waitFor(()=>evaluate('document.getElementById("send").dataset.phase==="empty"'));
  assert.equal(await evaluate('document.getElementById("send").disabled'),true);
  await screenshot(`artifacts/composer-empty-${scale}.png`);
  assert.equal(await evaluate('document.getElementById("chat-model").textContent'),'配置模型');
  await invoke('settings',{open:false});
  await evaluate('document.getElementById("chat-model").click()');
  await waitFor(async()=>(await invoke('state')).settingsOpen);
  await evaluate(`document.getElementById('prompt').value='   ';document.getElementById('prompt').dispatchEvent(new Event('input'))`);
  assert.equal(await evaluate('document.getElementById("send").disabled'),true);
  await evaluate(`document.getElementById('prompt').value='Configure fixture';document.getElementById('prompt').dispatchEvent(new Event('input'));document.getElementById('prompt').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',isComposing:true,bubbles:true}));document.getElementById('prompt').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',shiftKey:true,bubbles:true}))`);
  assert.ok(!(await invoke('state')).running);
  await evaluate(`document.getElementById('chat-form').requestSubmit();document.getElementById('prompt').value='';document.getElementById('prompt').dispatchEvent(new Event('input'))`);
  await evaluate(`document.getElementById('model-add').click();document.getElementById('model-name').value='Local test model';document.getElementById('model-base').value=${JSON.stringify(base+'/v1')};document.getElementById('model-name-id').value='fixture';document.getElementById('model-key').value='fixture-secret-do-not-store-plain';document.getElementById('model-form').requestSubmit()`);
  await waitFor(async()=> (await invoke('state')).settings.models.length===1);
  const state=await invoke('state');const model=state.settings.models[0];assert.equal(model.hasKey,true);assert.equal(model.key,undefined);
  const {DatabaseSync}=require('node:sqlite');
  const inspectSQL=(query,...args)=>{const db=new DatabaseSync(path.join(app.getPath('userData'),'dv-agent.sqlite'),{readOnly:true});try{return db.prepare(query).get(...args);}finally{db.close();}};
  assert.ok(inspectSQL('SELECT body FROM credentials WHERE key=?','model:'+model.id).body);
  assert.equal(inspectSQL('SELECT body FROM credentials WHERE key=?','model:'+model.id).body.includes('fixture-secret-do-not-store-plain'),false);
  assert.equal((await fs.readdir(app.getPath('userData'))).includes('models.json'),false);
  const clickModelEdit=id=>evaluate(`Array.from(document.querySelectorAll('[data-model-edit]')).find(b=>b.dataset.modelEdit===${JSON.stringify(id)}).click()`);
  await waitFor(()=>evaluate(`Array.from(document.querySelectorAll('[data-model-edit]')).some(b=>b.dataset.modelEdit===${JSON.stringify(model.id)})`));
  await clickModelEdit(model.id);
  await waitFor(()=>evaluate(`document.getElementById('model-key').value==='fixture-secret-do-not-store-plain'&&!document.getElementById('model-key').disabled`));
  assert.equal(await evaluate("document.getElementById('model-key').type"),'text');
  await screenshot('artifacts/credential-model-editor.png');
  await evaluate("document.querySelector('[data-cancel=\"model-form\"]').click()");
  assert.equal(await evaluate("document.getElementById('model-key').value"),'');
  process.env.DV_AGENT_MODEL_KEY_ENV_FIXTURE='environment-key-fixture';
  await invoke('model.save',{value:{id:'env-fixture',name:'Environment model',baseURL:base+'/v1',model:'fixture'}});
  await waitFor(()=>evaluate("!!document.querySelector('[data-model-edit=\"env-fixture\"]')"));
  await clickModelEdit('env-fixture');
  await waitFor(()=>evaluate("document.getElementById('model-key').value==='environment-key-fixture'"));
  await evaluate("document.getElementById('model-name').value='Renamed environment model';document.getElementById('model-form').requestSubmit()");
  await waitFor(()=>evaluate("document.getElementById('model-form').hidden"));
  assert.equal(inspectSQL('SELECT body FROM credentials WHERE key=?','model:env-fixture'),undefined);
  await invoke('model.remove',{id:'env-fixture'});delete process.env.DV_AGENT_MODEL_KEY_ENV_FIXTURE;
  for(const [id,type,secrets] of [['credential-stdio','stdio',{TOKEN:'visible-stdio-token'}],['credential-http','http',{Authorization:'Bearer visible-http-token'}]]){
    await invoke('mcp.save',{value:{id,name:id,type,command:'node',args:[],url:base+'/mcp',enabled:false,secrets}});
    await evaluate("document.querySelector('[data-section=\"mcp\"]').click()");
    await waitFor(()=>evaluate(`!!document.querySelector('[data-mcp-edit="${id}"]')`));
    await evaluate(`document.querySelector('[data-mcp-edit="${id}"]').click()`);
    await waitFor(()=>evaluate("document.getElementById('mcp-secrets').value!==''&&!document.getElementById('mcp-secrets').disabled"));
    assert.deepEqual(JSON.parse(await evaluate("document.getElementById('mcp-secrets').value")),secrets);
    await evaluate("document.getElementById('mcp-secrets').value=JSON.stringify({TOKEN:'updated-token'});document.getElementById('mcp-form').requestSubmit()");
    await waitFor(()=>evaluate("document.getElementById('mcp-form').hidden"));
    assert.deepEqual(await invoke('mcp.secrets.get',{id}),{TOKEN:'updated-token'});
    assert.equal(inspectSQL('SELECT body FROM credentials WHERE key=?','mcp:'+id).body.includes('updated-token'),false);
    await invoke('mcp.remove',{id});
  }
  await invoke('mcp.save',{value:{id:'builtin-figma',type:'builtin',provider:'figma',token:'visible-figma-token'}});
  await waitFor(()=>evaluate("!!document.querySelector('[data-builtin-credential-edit=\"builtin-figma\"]')"));
  await evaluate("document.querySelector('[data-builtin-credential-edit=\"builtin-figma\"]').click()");
  await waitFor(()=>evaluate("document.getElementById('builtin-token').value==='visible-figma-token'&&!document.getElementById('builtin-token').disabled"));
  assert.equal(await evaluate("document.getElementById('builtin-token').type"),'text');
  await screenshot('artifacts/credential-figma-editor.png');
  await invoke('settings',{open:false});
  await waitFor(()=>evaluate("document.getElementById('builtin-token').value===''") );
  const downloadsView=win.contentView.children.find(view=>view.webContents?.getURL().endsWith('downloads.html'));
  await assert.rejects(downloadsView.webContents.executeJavaScript("window.agentBrowser.invoke('mcp.secrets.get',{id:'builtin-figma'})"),/Untrusted caller/);
  await invoke('mcp.save',{value:{id:'builtin-figma',type:'builtin',provider:'figma',token:''}});
  if(process.env.DV_AGENT_CREDENTIAL_SMOKE_ONLY){
    console.log('Credential desktop smoke passed: plaintext model/MCP editors, encrypted storage, environment fallback, cleanup and trusted caller checks.');
    clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();return;
  }
  await invoke('settings',{open:true});
  await waitFor(()=>evaluate("!document.getElementById('settings-page').hidden"));
  await evaluate("document.querySelector('[data-section=\"models\"]').click()");
  const quotedId='fixture" data-injected="yes';
  await invoke('model.save',{value:{id:quotedId,name:'Attribute fixture',baseURL:base+'/v1',model:'fixture'}});
  await waitFor(()=>evaluate(`Array.from(document.querySelectorAll('[data-model-edit]')).some(b=>b.dataset.modelEdit===${JSON.stringify(quotedId)})`));
  assert.equal(await evaluate('document.querySelector("[data-injected]")===null'),true);
  await invoke('settings',{open:false});
  await waitFor(()=>evaluate('document.getElementById("settings-page").hidden && document.querySelectorAll("[data-model-option]").length===2 && !document.getElementById("chat-model").disabled'));
  await evaluate('document.getElementById("chat-model").click()');
  assert.equal(await evaluate('document.getElementById("chat-model").getAttribute("aria-expanded")'),'true');
  const menuLayout=await evaluate(`(()=>{const menu=document.getElementById('model-menu').getBoundingClientRect(),trigger=document.getElementById('chat-model').getBoundingClientRect(),panel=document.getElementById('ai-panel').getBoundingClientRect();return {width:menu.width,above:menu.bottom<trigger.top,inside:menu.left>=panel.left&&menu.right<=panel.right};})()`);
  assert.equal(menuLayout.width,280);assert.equal(menuLayout.above,true);assert.equal(menuLayout.inside,true);
  await screenshot(`artifacts/model-menu-${scale}.png`);
  await evaluate(`Array.from(document.querySelectorAll('[data-model-option]')).find(b=>b.dataset.modelOption===${JSON.stringify(quotedId)}).click()`);
  assert.equal(await evaluate('document.getElementById("chat-model").dataset.modelId'),quotedId);
  assert.equal(await evaluate('document.getElementById("model-menu").hidden'),true);
  assert.equal(await evaluate('document.activeElement.id'),'chat-model');
  await evaluate(`document.getElementById('chat-model').dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true}));document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'End',bubbles:true}))`);
  assert.equal(await evaluate('document.activeElement.id'),'chat-settings');
  await evaluate(`document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))`);
  assert.equal(await evaluate('document.getElementById("model-menu").hidden'),true);
  await evaluate(`document.getElementById('chat-model').click();document.getElementById('prompt').dispatchEvent(new PointerEvent('pointerdown',{bubbles:true}))`);
  assert.equal(await evaluate('document.getElementById("model-menu").hidden'),true);
  await evaluate(`document.getElementById('chat-model').dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true}));document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}))`);
  assert.equal(await evaluate('document.getElementById("chat-model").dataset.modelId'),model.id);
  assert.ok(!(await invoke('state')).running);
  const skillOptions=()=>evaluate('Array.from(document.querySelectorAll("#skill-options [role=option]"), option=>option.textContent)');
  await typeDraft('/');
  assert.equal(await evaluate('document.getElementById("skill-popup").hidden'),false);
  assert.equal((await skillOptions()).length,5);
  await keyDraft('Enter',{isComposing:true});
  assert.equal(await keyDraft('Tab',{isComposing:true}),true);
  assert.equal(await evaluate('document.getElementById("prompt").value'),'/');
  await keyDraft('Escape');
  assert.equal(await evaluate('document.getElementById("skill-popup").hidden'),true);
  assert.equal(await evaluate('document.getElementById("prompt").value'),'/');
  await typeDraft('/fig');
  assert.equal(await keyDraft('Tab',{shiftKey:true}),true);
  assert.equal(await evaluate('document.getElementById("skill-popup").hidden'),true);
  await typeDraft('/no-matching-skill');
  assert.equal(await keyDraft('Tab'),true);
  assert.equal(await evaluate('document.getElementById("prompt").value'),'/no-matching-skill');
  await typeDraft('/fig');
  assert.equal(await keyDraft('Tab'),false);
  assert.equal(await evaluate('document.getElementById("prompt").value'),'');
  assert.equal(await evaluate('document.activeElement.id'),'prompt');
  assert.equal(await evaluate('document.getElementById("selected-skill-name").textContent'),'/figma');
  assert.equal(await evaluate('getComputedStyle(document.getElementById("selected-skill-name")).fontWeight'),'600');
  const skillCloseLayout=()=>evaluate(`(()=>{
    const chip=document.getElementById('selected-skill'),label=document.getElementById('selected-skill-name'),button=document.getElementById('remove-selected-skill');
    const chipBounds=chip.getBoundingClientRect(),labelBounds=label.getBoundingClientRect(),buttonBounds=button.getBoundingClientRect();
    const badge=getComputedStyle(button,'::before'),icon=button.querySelector('.svg-icon').getBoundingClientRect();
    const badgeWidth=buttonBounds.width-parseFloat(badge.left)-parseFloat(badge.right);
    const badgeHeight=buttonBounds.height-parseFloat(badge.top)-parseFloat(badge.bottom);
    const badgeTop=buttonBounds.top+parseFloat(badge.top),badgeRight=buttonBounds.right-parseFloat(badge.right);
    return {corner:badgeTop<chipBounds.top&&badgeTop+badgeHeight>chipBounds.top&&badgeRight>chipBounds.right,
      circle:badgeWidth===10&&badgeHeight===10&&badge.borderRadius==='50%',hitArea:buttonBounds.width===16&&buttonBounds.height===16,
      iconSize:icon.width,clear:labelBounds.right<=buttonBounds.left,truncated:label.scrollWidth>label.clientWidth};
  })()`);
  assert.deepEqual(await skillCloseLayout(),{corner:true,circle:true,hitArea:true,iconSize:8,clear:true,truncated:false});
  assert.equal(await evaluate('document.getElementById("send").disabled'),false);
  assert.ok(!(await invoke('state')).running);
  await invoke('skill.toggle',{id:'fixture-skill',enabled:true});
  await typeDraft('/Fixture');
  await waitFor(async()=>(await skillOptions()).some(option=>option.includes('Fixture skill')));
  await evaluate('document.querySelector("#skill-options [role=option]").click()');
  assert.equal(await evaluate('document.getElementById("selected-skill-name").textContent'),'/Fixture skill');
  assert.equal(await evaluate('document.getElementById("send").disabled'),true);
  await typeDraft('/');
  await keyDraft('ArrowDown');
  assert.equal(await keyDraft('Tab'),false);
  assert.equal(await evaluate('document.getElementById("selected-skill-name").textContent'),'/Fixture skill');
  assert.ok(!(await invoke('state')).running);
  await evaluate(`(()=>{document.getElementById('chat-form').style.width='165px';document.getElementById('selected-skill-name').textContent='/'+ 'Long skill name '.repeat(12);})()`);
  assert.deepEqual(await skillCloseLayout(),{corner:true,circle:true,hitArea:true,iconSize:8,clear:true,truncated:true});
  await evaluate(`document.getElementById('chat-form').style.removeProperty('width')`);
  await typeDraft('保留这段草稿');
  assert.equal(await evaluate(`(()=>{const button=document.getElementById('remove-selected-skill');button.focus();return document.activeElement===button&&button.tabIndex===0;})()`),true);
  await evaluate('document.getElementById("remove-selected-skill").click()');
  assert.equal(await evaluate('document.getElementById("selected-skill").hidden'),true);
  assert.equal(await evaluate('document.activeElement.id'),'prompt');
  assert.equal(await evaluate('document.getElementById("prompt").value'),'保留这段草稿');
  await invoke('skill.toggle',{id:'fixture-skill',enabled:false});
  await typeDraft('https://figma.com');
  assert.equal(await evaluate('document.getElementById("skill-popup").hidden'),true);
  await typeDraft('/');
  await evaluate('document.getElementById("messages").dispatchEvent(new PointerEvent("pointerdown",{bubbles:true}))');
  assert.equal(await evaluate('document.getElementById("skill-popup").hidden'),true);
  await typeDraft('');
  await evaluate(`document.getElementById('chat-model').click();Array.from(document.querySelectorAll('[data-model-option]')).find(b=>b.dataset.modelOption===${JSON.stringify(model.id)}).click()`);
  assert.equal(await evaluate('document.querySelector("[data-model-option][aria-checked=true]").dataset.modelOption'),model.id);
  await evaluate(`document.getElementById('chat-model').click();document.getElementById('chat-settings').click()`);
  await waitFor(async()=>(await invoke('state')).settingsOpen);
  const extraModels=[];
  for(let i=0;i<9;i++)extraModels.push(await invoke('model.save',{value:{name:'A very long configured model name that must be truncated '+i,baseURL:base+'/v1',model:'long-model-id-for-menu-scroll-fixture-'+i}}));
  await invoke('settings',{open:false});
  await waitFor(()=>evaluate('document.querySelectorAll("[data-model-option]").length===11'));
  await evaluate('document.getElementById("chat-model").click()');
  const scrolling=await evaluate(`(()=>{const list=document.querySelector('.model-options'),menu=document.getElementById('model-menu').getBoundingClientRect(),panel=document.getElementById('ai-panel').getBoundingClientRect(),label=document.querySelectorAll('.model-option-name')[2];return {scrolls:list.scrollHeight>list.clientHeight,above:menu.top>=panel.top,truncated:label.scrollWidth>label.clientWidth};})()`);
  assert.deepEqual(scrolling,{scrolls:true,above:true,truncated:true});
  await screenshot(`artifacts/model-menu-scroll-${scale}.png`);
  await evaluate(`document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))`);
  for(const id of extraModels)await invoke('model.remove',{id});
  await invoke('settings',{open:true});
  await waitFor(()=>evaluate('!document.getElementById("settings-page").hidden'));
  const clickConfig=(flag,id)=>evaluate(`[...document.querySelectorAll('[data-${flag}]')].find(b=>b.getAttribute('data-${flag}')===${JSON.stringify(id)}).click()`);
  const dialogOpen=()=>evaluate('document.getElementById("settings-confirm").open');
  const checkConfirmation=async(name,unchanged)=>{
    assert.equal(await dialogOpen(),true);
    assert.equal(await evaluate('document.activeElement.id'),'settings-confirm-cancel');
    assert.ok((await evaluate('document.getElementById("settings-confirm-detail").textContent')).includes(name));
    assert.equal(await unchanged(),true);
  };
  const exerciseConfirmation=async(open,name,unchanged)=>{
    const openDialog=()=>waitFor(async()=>{if(!await dialogOpen())await open();return dialogOpen();});
    await openDialog();
    await checkConfirmation(name,unchanged);
    await click('#settings-confirm-cancel');
    await waitFor(async()=>!await dialogOpen());
    assert.equal(await unchanged(),true);
    await openDialog();
    await checkConfirmation(name,unchanged);
    await click('#settings-confirm-action');
    await waitFor(async()=>!await unchanged());
  };
  const hasConfig=(list,id)=>async()=>(await invoke('state')).settings[list].some(item=>item.id===id);
  async function keepEditorFocused(id,update,updated){
    await waitFor(()=>evaluate(`!document.getElementById(${JSON.stringify(id)}).form.querySelector('[type="submit"]').disabled`));
    const blurCount=await evaluate(`(()=>{
      const input=document.getElementById(${JSON.stringify(id)}),form=input.form;
      const fixture=window.editorFixture={input,form,parent:form.parentElement,blurs:0};
      input.value='测试草稿';input.focus();input.setSelectionRange(1,3);
      input.addEventListener('blur',()=>fixture.blurs++,{once:true});
      return fixture.blurs;
    })()`);
    assert.equal(blurCount,0);
    await update();
    await waitFor(()=>evaluate(updated));
    assert.deepEqual(await evaluate(`(()=>{
      const {input,form,parent,blurs}=window.editorFixture;
      return [input===document.activeElement,form.parentElement===parent,blurs,input.value,input.selectionStart,input.selectionEnd];
    })()`),[true,true,0,'测试草稿',1,3]);
  }
  await click('[data-section=models]');
  await clickConfig('model-edit',model.id);
  await keepEditorFocused('model-name',()=>invoke('model.save',{value:{...model,model:'fixture-updated'}}),
    'document.getElementById("model-list").textContent.includes("fixture-updated")');
  await click('[data-cancel=model-form]');
  await invoke('model.save',{value:{...model}});
  await exerciseConfirmation(()=>clickConfig('model-remove',quotedId),'Attribute fixture',hasConfig('models',quotedId));
  await waitFor(async()=>(await invoke('state')).settings.models.length===1);
  await click('[data-section=skills]');
  assert.equal(await evaluate('document.querySelector("[data-skill-service=builtin-figma]").closest(".config-card").querySelector(".badge").textContent'),'内置');
  const external=(await invoke('state')).settings.skills.find(skill=>skill.id==='fixture-skill');
  const builtinDirectory=path.join(app.getPath('userData'),'skills','builtin','figma');
  assert.equal(path.dirname(external.directory),path.join(app.getPath('userData'),'skills','external'));
  const opened=[],openPath=shell.openPath;
  try{
    shell.openPath=async directory=>{opened.push(directory);return '';};
    await click('[data-skill-directory=builtin-figma]');
    await waitFor(()=>opened.length===1);
    await click('[data-skill-directory=fixture-skill]');
    await waitFor(()=>opened.length===2);
    assert.deepEqual(opened,[builtinDirectory,external.directory]);
    for(const file of ['SKILL.md','registration.js','scripts/server.mjs','scripts/export.js'])await fs.access(path.join(builtinDirectory,file));
    const content=await evaluate('document.getElementById("section-skills").textContent');
    assert.ok(!content.includes(builtinDirectory)&&!content.includes(external.directory));
    assert.equal(await evaluate('document.querySelector("#section-skills pre, #section-skills .skill-path")'),null);
  }finally{shell.openPath=openPath;}
  await click('[data-skill-service=builtin-figma]');
  assert.equal(await evaluate('document.getElementById("section-mcp").hidden'),false);
  assert.equal(await evaluate('document.getElementById("builtin-credential-form").hidden'),false);
  await click('[data-cancel=builtin-credential-form]');
  await click('[data-section=skills]');
  await exerciseConfirmation(()=>clickConfig('skill-remove','fixture-skill'),'Fixture skill',hasConfig('skills','fixture-skill'));
  assert.equal(await fs.readFile(path.join(app.getPath('userData'),'fixture-skill','SKILL.md'),'utf8'),'# Fixture skill');

  await click('[data-section=mcp]');
  const custom={id:'fixture-mcp',name:'Fixture MCP',type:'stdio',command:'node',args:[],enabled:false};
  await invoke('mcp.save',{value:{...custom,secrets:{TOKEN:'mcp-fixture-secret'}}});
  await waitFor(()=>evaluate('!!document.querySelector("[data-mcp-edit=fixture-mcp]")'));
  const getMcp=async id=>(await invoke('state')).settings.mcp.find(item=>item.id===id);
  await clickConfig('mcp-edit',custom.id);
  await keepEditorFocused('mcp-name',()=>invoke('mcp.save',{value:{...custom,command:'node.exe'}}),
    'document.querySelector("[data-mcp-card=fixture-mcp]").textContent.includes("node.exe")');
  await evaluate('document.getElementById("mcp-name").value="Fixture MCP updated";document.getElementById("mcp-secrets").value="{}"');
  const submitMcp=()=>evaluate('document.getElementById("mcp-form").requestSubmit()');
  const mcpHasSecrets=async()=>(await getMcp(custom.id)).hasSecrets;
  await submitMcp();
  await checkConfirmation(custom.name,mcpHasSecrets);
  win.webContents.debugger.attach();
  try{
    for(const type of ['keyDown','keyUp']){
      await win.webContents.debugger.sendCommand('Input.dispatchKeyEvent',{type,key:'Escape',code:'Escape',windowsVirtualKeyCode:27});
    }
    await waitFor(async()=>!await dialogOpen());
  }finally{win.webContents.debugger.detach();}
  assert.equal(await mcpHasSecrets(),true);
  assert.equal((await getMcp(custom.id)).name,custom.name);
  assert.equal(await evaluate('document.getElementById("mcp-secrets").value'),'{}');
  assert.equal(await evaluate('document.getElementById("mcp-name").value'),'Fixture MCP updated');
  await exerciseConfirmation(submitMcp,custom.name,mcpHasSecrets);
  assert.equal((await getMcp(custom.id)).name,'Fixture MCP updated');
  await waitFor(()=>evaluate('document.getElementById("mcp-form").hidden && document.querySelector("[data-mcp-edit=fixture-mcp]").closest(".config-card").textContent.includes("Fixture MCP updated")'));
  await exerciseConfirmation(()=>clickConfig('mcp-remove',custom.id),'Fixture MCP updated',hasConfig('mcp',custom.id));

  const figmaId='builtin-figma';
  await invoke('mcp.save',{value:{id:figmaId,type:'builtin',provider:'figma',token:'figma-fixture-token'}});
  await invoke('mcp.toggle',{id:figmaId,enabled:true});
  await waitFor(()=>evaluate('document.querySelector("[data-builtin-credential-edit=builtin-figma]")?.closest(".config-card").textContent.includes("已保存")'));
  await clickConfig('builtin-credential-edit',figmaId);
  await keepEditorFocused('builtin-token',()=>invoke('mcp.toggle',{id:figmaId,enabled:false}),
    'document.querySelector("[data-mcp-card=builtin-figma]").textContent.includes("已停用")');
  await exerciseConfirmation(()=>click('#builtin-credential-clear'),'停用内置 Figma 服务',async()=>(await getMcp(figmaId)).hasSecrets);
  assert.equal((await getMcp(figmaId)).enabled,false);
  await click('[data-section=models]');
  await evaluate('document.getElementById("chat-history").click()');
  await waitFor(()=>evaluate('!!document.querySelector("[data-history-more]")'));
  await evaluate('document.querySelector("[data-history-more]").click()');
  await waitFor(()=>evaluate('document.querySelectorAll("[data-chat]").length===61'));
  assert.equal(await evaluate('getComputedStyle(document.getElementById("messages")).visibility'),'hidden');
  assert.deepEqual(await evaluate('Array.from(document.querySelectorAll(".history-group")).map(e=>e.textContent).slice(0,2)'),['今天','昨天']);
  await evaluate(`document.getElementById('history-search').value='hISTORY 0';document.getElementById('history-search').dispatchEvent(new Event('input'))`);
  await waitFor(()=>evaluate('document.querySelectorAll("[data-chat]").length===1'));
  assert.equal(await evaluate('document.querySelector("[data-chat]").dataset.chat'),'history-000');
  await evaluate(`document.querySelector('[data-pin-chat="history-000"]').click()`);
  await waitFor(()=>evaluate('document.querySelector(".history-group")?.textContent==="置顶"'));
  await evaluate(`document.getElementById('history-search').value='';document.getElementById('history-search').dispatchEvent(new Event('input'))`);
  await waitFor(()=>evaluate('document.querySelectorAll("[data-chat]").length===50'));
  assert.equal(await evaluate('document.querySelector("[data-chat]").dataset.chat'),'history-000');
  await evaluate(`document.querySelector('[data-pin-chat="history-000"]').click()`);
  await waitFor(()=>evaluate('document.querySelector(".history-group")?.textContent!=="置顶"'));
  await evaluate('document.querySelector("[data-history-more]").click()');
  await waitFor(()=>evaluate('document.querySelectorAll("[data-chat]").length===61'));
  await evaluate(`document.querySelector('[data-history-menu="history-059"]').focus()`);
  await fs.mkdir('artifacts',{recursive:true});await screenshot('artifacts/browser-history.png');
  await evaluate(`document.querySelector('[data-history-menu="history-059"]').click()`);
  assert.equal(await evaluate('document.querySelector(".history-menu[role=menu]")!==null'),true);
  await evaluate(`document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))`);
  assert.equal(await evaluate('document.querySelector(".history-menu[role=menu]")===null'),true);
  await evaluate(`document.querySelector('[data-history-menu="history-058"]').click();document.querySelector('[data-delete-chat="history-058"]').click()`);
  await (await openHistoryOverlay(win)).webContents.executeJavaScript('document.getElementById("history-delete-cancel").click()');
  await waitFor(()=>!historyOverlay(win));
  assert.ok(await invoke('chat.get',{id:'history-058'}));
  await evaluate(`document.querySelector('[data-history-menu="history-058"]').click();document.querySelector('[data-delete-chat="history-058"]').click()`);
  await (await openHistoryOverlay(win)).webContents.executeJavaScript('document.getElementById("history-delete-confirm").click()');
  await waitFor(async()=>!(await invoke('chat.get',{id:'history-058'})));
  await waitFor(()=>evaluate('!!document.querySelector("[data-history-more]")'));
  await evaluate('document.querySelector("[data-history-more]").click()');
  await waitFor(()=>evaluate('document.querySelectorAll("[data-chat]").length===60'));
  await evaluate(`document.querySelector('[data-chat="history-000"]').click()`);
  await waitFor(()=>evaluate('!!document.querySelector("[data-messages-more]:not([hidden])")'));
  assert.equal(await evaluate('document.querySelectorAll(".message").length'),100);
  await evaluate('document.querySelector("[data-messages-more]").click()');
  await waitFor(()=>evaluate('document.querySelectorAll(".message").length===200'));
  assert.equal(await evaluate('document.querySelectorAll(".trace").length'),0);
  assert.equal((await invoke('state')).activeChat,'history-000');
  await evaluate('document.getElementById("chat-history").click()');
  await waitFor(()=>evaluate('!!document.querySelector("[data-chat=history-060]")'));
  await evaluate(`document.querySelector('[data-chat="history-060"]').click()`);
  await waitFor(async()=>(await invoke('state')).activeChat==='history-060');
  await invoke('settings',{open:false});await waitFor(()=>evaluate('document.getElementById("settings-page").hidden && !document.getElementById("new-page").hidden'));
  await fs.mkdir('artifacts',{recursive:true});await screenshot('artifacts/browser-home.png');
  await invoke('navigate',{url:base});const first=(await invoke('state')).active;
  await evaluate('document.querySelector("#new-tab svg path").dispatchEvent(new MouseEvent("click",{bubbles:true}))');
  await waitFor(async()=>(await invoke('state')).tabs.length===2);const id=(await invoke('state')).active;
  await invoke('navigate',{url:base+'/#second'});assert.equal((await invoke('state')).tabs.length,2);await invoke('tab.close',{id});assert.equal((await invoke('state')).active,first);
  const guest=win.contentView.children[0].webContents;
  const loading=invoke('navigate',{url:base+'/slow'});
  await waitFor(()=>evaluate('document.querySelector("#reload svg").dataset.iconName==="close" && !!document.querySelector(".tab-glyph .icon-spin")'));
  await evaluate('document.querySelector("#reload svg path").dispatchEvent(new MouseEvent("click",{bubbles:true}))');
  await loading;await waitFor(()=>evaluate('document.querySelector("#reload svg").dataset.iconName==="reload" && !document.querySelector(".tab-glyph .icon-spin")'));
  await invoke('navigate',{url:base});
  assert.equal(guest.getLastWebPreferences().nodeIntegration,false);assert.equal(await guest.executeJavaScript('typeof window.agentBrowser'),'undefined');
  // Exercise the real UI, model SSE loop, page snapshot references and permission buttons.
  const firstRead=holdBrowserRead=holdNext();
  await evaluate(`document.getElementById('prompt').value='输入名字并点击问候';document.getElementById('prompt').dispatchEvent(new Event('input'))`);
  assert.equal(await evaluate('document.getElementById("send").dataset.phase'),'ready');
  assert.equal(await evaluate('document.querySelector("#send svg").dataset.iconName'),'send');
  await screenshot(`artifacts/composer-ready-${scale}.png`);
  const submitting=await evaluate(`document.getElementById('chat-form').requestSubmit();document.getElementById('chat-form').requestSubmit();const b=document.getElementById('send');document.getElementById('prompt').value='下一条草稿';document.getElementById('prompt').dispatchEvent(new Event('input'));({phase:b.dataset.phase,disabled:b.disabled,busy:b.getAttribute('aria-busy')})`);
  assert.deepEqual(submitting,{phase:'submitting',disabled:true,busy:'true'});
  await verifyToolPhases(firstRead);
  await waitFor(()=>evaluate('!document.getElementById("stop").hidden && document.getElementById("stop").dataset.phase==="running"'));
  assert.equal(await evaluate('document.getElementById("stop").getAttribute("aria-label")'),'停止生成');
  assert.equal(await evaluate('document.getElementById("prompt").value'),'下一条草稿');
  assert.equal(await evaluate('document.getElementById("stop").textContent'),'');
  assert.equal(await evaluate('document.getElementById("chat-model").disabled'),true);
  assert.equal(await evaluate('document.getElementById("model-menu").hidden'),true);
  await screenshot(`artifacts/composer-running-${scale}.png`);
  assert.equal(await guest.executeJavaScript('document.querySelector("input").value'),'');
  await approveAndVerifyToolCompletion();
  await waitFor(async()=>{const s=await invoke('state');const list=await invoke('chat.list');const c=list.items[0]?await invoke('chat.get',{id:list.items[0].id}):null;return !s.running&&c?.messages.items.at(-1)?.content?.includes('Hello Agent Browser');});
  assert.equal(await guest.executeJavaScript('document.querySelector("output").textContent'),'Hello Agent Browser');
  assert.equal(modelRequests,8);
  await waitFor(()=>evaluate('document.getElementById("send").dataset.phase==="ready" && !document.getElementById("send").disabled'));
  await waitFor(()=>evaluate('document.getElementById("messages").textContent.includes("Hello Agent Browser")'));
  await screenshot('artifacts/browser-agent.png');
  // Native child views need a visible display surface for their own screenshot.
  win.showInactive();await new Promise(r=>setTimeout(r,500));
  try {
    await fs.writeFile('artifacts/browser-webpage.png',(await guest.capturePage()).toPNG());
    const {desktopCapturer}=require('electron');const sources=await desktopCapturer.getSources({types:['window'],thumbnailSize:{width:1440,height:960}});
    const own=sources.find(s=>s.id===win.getMediaSourceId());if(own)await fs.writeFile('artifacts/browser-window.png',own.thumbnail.toPNG());
  } catch(error) {
    if(!String(error.message).includes('display surface not available'))throw error;
    console.log('Optional native screenshot skipped: display surface unavailable.');
  } finally {win.hide();}
  // An untrusted guest cannot call application IPC and stale references cannot click a new document.
  const {BrowserTools}=require('../dist/desktop/browser-tools.js');let revision=1;
  const tools=new BrowserTools({get:()=>({id:first,get revision(){return revision;},view:{webContents:guest}})});
  const snap=await tools.run('browser_read',{}, {tabId:first},async()=>{});revision++;
  await assert.rejects(tools.run('browser_click',{ref:snap.elements.find(e=>e.tag==='button').ref},{tabId:first},async()=>{}),/失效/);
  await assert.rejects(guest.executeJavaScript(`window.agentBrowser.invoke('state')`));
  await invoke('settings',{open:true});await waitFor(()=>evaluate('!document.getElementById("settings-page").hidden'));await screenshot('artifacts/browser-settings.png');
  const completed=await invoke('state');const runs=await invoke('run.list');assert.equal(runs.items[0].status,'succeeded');assert.ok(runs.items[0].runId);assert.equal(completed.chats,undefined);
  await invoke('backend.restart');
  const restored=await invoke('state');assert.equal(restored.backend.status,'ready');assert.equal(restored.settings.models[0].id,model.id);assert.equal(restored.settings.models[0].hasKey,true);
  assert.match((await invoke('chat.get',{id:(await invoke('chat.list')).items[0].id})).messages.items.at(-1).content,/Hello Agent Browser/);
  assert.equal(inspectSQL('SELECT url FROM browser_tabs WHERE position=0').url,base+'/');
  await invoke('model.test',{id:model.id});assert.equal(modelRequests,9);
  await invoke('settings',{open:false});
  await waitFor(()=>evaluate('document.getElementById("settings-page").hidden'));
  const skillChatId=(await invoke('chat.list')).items[0].id;
  const selectFigma=async()=>{await typeDraft('/fig');await keyDraft('Enter');};
  const assertFigmaSend=async text=>{
    await keyDraft('Enter');
    await waitFor(async()=>{
      const chat=await invoke('chat.get',{id:skillChatId});
      const messages=chat.messages.items;
      const userIndex=messages.findLastIndex(message=>message.role==='user'&&message.content===text);
      if(userIndex<0||!messages.at(-1)?.content.includes('请粘贴 Figma 设计链接'))return false;
      const skillCall=messages[userIndex+1]?.tool_calls?.[0]?.function;
      assert.equal(skillCall?.name,'skill_read');
      assert.equal(JSON.parse(skillCall.arguments).id,'builtin-figma');
      return true;
    });
    await waitFor(()=>evaluate('document.getElementById("send").dataset.phase==="empty" && document.getElementById("selected-skill").hidden && !document.getElementById("prompt").value'));
  };
  await selectFigma();
  await assertFigmaSend('/figma');
  await selectFigma();
  await typeDraft('x'.repeat(30001));await keyDraft('Enter');
  await waitFor(()=>evaluate('document.getElementById("send").dataset.phase==="ready" && document.getElementById("toast").textContent.includes("请输入 1–30000 字的消息")'));
  assert.equal(await evaluate('document.getElementById("prompt").value.length'),30001);
  assert.equal(await evaluate('document.getElementById("selected-skill-name").textContent'),'/figma');
  const question='这个画板用了哪些颜色？';
  await typeDraft(question);
  await assertFigmaSend(question);
  assert.equal(modelRequests,9);
  await verifyStreaming(skillChatId);
  assert.equal(modelRequests,12);
  await fs.writeFile('artifacts/desktop-smoke.json',JSON.stringify({passed:true,checks:['multi-tab navigation','AI sidebar','model form','encrypted key','real SSE model loop','page read/input/click','session authorization','stale element rejection','isolated guest','streaming scroll and phases'],modelRequests},null,2));
  console.log('Desktop smoke passed: browser, model UI, encryption, real AI loop, page tools and authorization.');
  clearTimeout(deadline);server.closeAllConnections();server.close();app.quit();

  async function verifyToolPhases(read){
    await read.captured;
    try{
      await waitFor(async()=>await phaseText()==='正在执行工具');
      await click('.work-step > summary');
      await click('.message-tools .trace summary');
      await click('.message-tools .trace summary');
      await click('.work-step > summary');
    }finally{read.release();}
    await waitFor(async()=>!!(await invoke('state')).permission);
    await waitFor(async()=>await phaseText()==='等待授权');
    assert.equal(await evaluate('document.querySelector(".trace-group").open'),false);
  }

  async function approveAndVerifyToolCompletion(){
    const reply=holdModelReply=holdNext();
    await click('[data-permit=session]');
    await reply.captured;
    try{
      await waitFor(async()=>await phaseText()==='等待模型回复');
    }finally{reply.release();}
  }

  async function verifyStreaming(chatId){
    const scrollInfo=()=>evaluate(`(()=>{const box=document.getElementById('messages');return {top:box.scrollTop,gap:box.scrollHeight-box.scrollTop-box.clientHeight};})()`);
    const matchesReply=text=>evaluate(`[...document.querySelectorAll('.turn-answer')].at(-1)?.textContent.includes(${JSON.stringify(text)})`);
    const traceStates=()=>evaluate(`[...document.querySelectorAll('.trace')].map(row=>({open:row.open,visible:row.lastElementChild.checkVisibility()}))`);
    const goToHistoryChat=async id=>{
      await evaluate('document.getElementById("chat-history").click()');
      if(id==='history-000')await evaluate(`(()=>{const search=document.getElementById('history-search');search.value='History 0';search.dispatchEvent(new Event('input'));})()`);
      const selector=`[data-chat="${id}"]`;
      await waitFor(()=>evaluate(`!!document.querySelector(${JSON.stringify(selector)})`));
      await evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
      await waitFor(async()=>(await invoke('state')).activeChat===id&&await evaluate('document.getElementById("history").hidden'));
    };
    const closedTraces=await traceStates();
    assert.ok(closedTraces.length>=2);
    assert.ok(closedTraces.every(row=>!row.open&&!row.visible));
    await click('.work-step > summary');
    await click('.trace:first-child > summary');
    assert.deepEqual(await traceStates(),[{open:true,visible:true},...closedTraces.slice(1)]);
    await evaluate('document.querySelectorAll(".message-tools .trace")[1].firstElementChild.click()');
    assert.deepEqual((await traceStates()).slice(0,2),[{open:true,visible:true},{open:true,visible:true}]);
    await evaluate('document.querySelectorAll(".message-tools .trace")[1].firstElementChild.click()');
    await typeDraft(streamPrompt);await keyDraft('Enter');
    await waitFor(()=>!!streamResponse);
    await waitFor(async()=>await phaseText()==='等待模型回复');
    streamChunk('流式首段\n'+ '检查长回复的滚动行为。\n'.repeat(70));
    await waitFor(async()=>await matchesReply('流式首段')&&(await scrollInfo()).top>0&&(await scrollInfo()).gap<=1);
    await waitFor(async()=>await phaseText()==='正在生成');
    const older=holdChatPage={id:chatId,...holdNext()};
    win.webContents.send('app:event',{type:'state'});
    const oldPage=await older.captured;
    assert.match(oldPage.messages.items.at(-1).content,/流式首段/);
    oldPage.traces.items[0].detail='延迟快照已应用';
    const linked=oldPage.linkedTraces?.find(trace=>trace.id===oldPage.traces.items[0].id);if(linked)linked.detail='延迟快照已应用';
    try{
      for(let i=0;i<25;i++)streamChunk(`\n小片段 ${i} **加粗**\n`);
      await waitFor(async()=>await matchesReply('小片段 24')&&(await scrollInfo()).gap<=2);
    }finally{older.release();}
    await waitFor(()=>evaluate('document.querySelector(".message-list").textContent.includes("延迟快照已应用")'));
    assert.equal(await matchesReply('小片段 24'),true);
    assert.equal(await evaluate("[...document.querySelectorAll('.turn-answer')].at(-1)?.querySelector('strong')?.textContent"),'加粗');
    assert.equal(await evaluate('document.querySelector(".trace-group").open'),false);
    assert.deepEqual(await traceStates(),[{open:true,visible:true},...closedTraces.slice(1)]);
    await evaluate('document.getElementById("messages").scrollTop=40');
    streamChunk('\n阅读历史时追加。\n'+'更多流式内容。\n'.repeat(20));
    await waitFor(()=>matchesReply('阅读历史时追加。'));
    await evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
    assert.equal((await scrollInfo()).top,40);
    await evaluate(`(()=>{const box=document.getElementById('messages');box.scrollTop=box.scrollHeight;})()`);
    streamChunk('\n回到底部后追加。\n'+'继续跟随新内容。\n'.repeat(20));
    await waitFor(async()=>await matchesReply('回到底部后追加。')&&(await scrollInfo()).gap<=2);

    await goToHistoryChat('history-000');
    await waitFor(async()=>await phaseText()==='');
    assert.equal(await evaluate('document.querySelectorAll(".trace").length'),0);
    await click('[data-messages-more]');
    await waitFor(()=>evaluate('document.querySelectorAll(".message.user").length===200'));
    await evaluate(`(()=>{const box=document.getElementById('messages');box.scrollTop=box.scrollHeight-box.clientHeight-40;})()`);
    const historyScroll=await scrollInfo();
    assert.ok(historyScroll.top>0&&historyScroll.gap>1);
    streamChunk('\n后台追加一段。');
    await waitFor(async()=>(await invoke('chat.get',{id:chatId})).messages.items.at(-1)?.content?.includes('后台追加一段'));
    await evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
    assert.equal((await scrollInfo()).top,historyScroll.top);
    await goToHistoryChat(chatId);
    await waitFor(async()=>await matchesReply('后台追加一段')&&(await scrollInfo()).gap<=1);
    assert.ok((await traceStates()).every(row=>!row.open));
    streamChunk('\n回复结束。');streamResponse.end('data: [DONE]\n\n');
    await waitFor(async()=>!(await invoke('state')).running&&await matchesReply('回复结束。')&&await evaluate('document.getElementById("stop").hidden'));
    await waitFor(async()=>await phaseText()==='');
    await evaluate('document.getElementById("messages").scrollTop=0');
    await evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
    assert.equal((await scrollInfo()).top,0);
    streamResponse=null;
    await typeDraft(truncatePrompt);await keyDraft('Enter');
    await waitFor(()=>!!streamResponse);
    streamChunk('达到上限前的正文');
    streamResponse.end('data: {"choices":[{"finish_reason":"length"}]}\n\ndata: [DONE]\n\n');
    await waitFor(async()=>!(await invoke('state')).running&&await matchesReply('内容已截断'));
    assert.equal((await invoke('run.list')).items[0].status,'failed');
    await goToHistoryChat('history-000');
    await goToHistoryChat(chatId);
    await waitFor(()=>evaluate(`['达到上限前的正文','内容已截断'].every(text=>document.querySelector('.message-list').textContent.includes(text))`));

    streamResponse=null;
    await typeDraft(cancelPrompt);await keyDraft('Enter');
    await waitFor(()=>!!streamResponse);
    streamChunk('停止前的正文');
    await waitFor(async()=>await matchesReply('停止前的正文')&&await phaseText()==='正在生成');
    await click('#stop');
    await waitFor(async()=>!(await invoke('state')).running&&await matchesReply('已停止')&&await phaseText()==='');
    assert.equal((await invoke('run.list')).items[0].status,'cancelled');
  }
}).catch(async error=>{console.error(error);await restoreClipboard().catch(()=>{});clearTimeout(deadline);server?.closeAllConnections();server?.close();app.exit(1);});
