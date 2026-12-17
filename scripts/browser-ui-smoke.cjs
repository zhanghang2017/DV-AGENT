const assert = require('node:assert/strict');
const {createServer} = require('node:http');
const {writeFileSync} = require('node:fs');
const {writeFile} = require('node:fs/promises');
const {join} = require('node:path');
const {app, BrowserWindow, dialog, ipcMain, session} = require('electron');

const directory = process.env.DV_AGENT_DATA_DIR;
if (!directory) throw new Error('Run through scripts/run-smoke.mjs --browser-ui');
app.setPath('userData', directory);
app.setPath('sessionData', directory);
app.disableHardwareAcceleration();
writeFileSync(join(directory,'models.json'),'[]');
process.env.MODAL_TOKEN_ID = 'ak-fixture-env-id';
process.env.MODAL_TOKEN_SECRET = 'as-fixture-env-secret';

let failNext;
const register = ipcMain.handle.bind(ipcMain);
ipcMain.handle = (channel, handler) => register(channel, (event, method, args) => {
  if (channel === 'app:invoke' && method === failNext) {
    failNext = undefined;
    throw new Error('Fixture failure');
  }
  return handler(event, method, args);
});
require('../dist/desktop/main.js');

async function waitFor(check, label) {
  for (let attempt = 0; attempt < 150; attempt++) {
    if (await check()) return;
    await new Promise(resolve => setTimeout(resolve, 60));
  }
  throw new Error(`Timed out: ${label}`);
}

const server = createServer((request, response) => {
  response.setHeader('Content-Type', 'text/html; charset=utf-8');
  if (request.url === '/login') {
    response.end('<title>Login fixture</title><form method="post" action="/login-complete"><label>Username <input name="username"></label><label>Password <input name="password" type="password"></label><button>Sign in</button></form>');
    return;
  }
  if (request.url === '/login-complete') {
    request.resume();
    // Allow the page preload to stage the submitted credentials before navigation commits.
    setTimeout(() => response.end('<title>Signed in</title>'), 250);
    return;
  }
  response.end('<title>History fixture</title><p>Test page</p>');
});
const deadline = setTimeout(() => app.exit(1), 60000);

(async () => {
  await Promise.all([app.whenReady(), new Promise(resolve => server.listen(0, '127.0.0.1', resolve))]);
  await waitFor(() => BrowserWindow.getAllWindows().length, 'main window');
  const win = BrowserWindow.getAllWindows()[0];
  const page = win.webContents;
  page.setBackgroundThrottling(false);
  page.on('console-message', event => { if (event.level === 'error') console.error(event.message); });
  const evaluate = source => page.executeJavaScript(source);
  const query = selector => `document.querySelector(${JSON.stringify(selector)})`;
  const visible = selector => evaluate(`!!${query(selector)}?.checkVisibility()`);
  const click = selector => evaluate(`${query(selector)}.click()`);
  const fill = (selector, value) => evaluate(`(()=>{const input=${query(selector)};input.value=${JSON.stringify(value)};input.dispatchEvent(new Event('input',{bubbles:true}));})()`);
  const key = async keyCode => {
    page.sendInputEvent({type:'keyDown', keyCode});
    page.sendInputEvent({type:'keyUp', keyCode});
  };
  const invoke = (method, args = {}) => evaluate(`window.agentBrowser.invoke(${JSON.stringify(method)},${JSON.stringify(args)})`);
  const open = async (section, selector) => {
    await invoke('settings', {open:true, section});
    await waitFor(() => visible(selector), section);
  };
  const screenshot = async name => {
    await evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
    await writeFile(`artifacts/browser-ui-${name}.png`, (await page.capturePage(undefined,{stayHidden:true,stayAwake:true})).toPNG());
  };
  const waitForToast = () => waitFor(async () => !(await visible('#toast')), 'toast dismissed');
  const sameRow = (left, right) => evaluate(`(() => {
    const a = ${query(left)}.getBoundingClientRect(), b = ${query(right)}.getBoundingClientRect();
    return a.bottom > b.top && b.bottom > a.top;
  })()`);
  const assertRegular = async (...selectors) => {
    for (const selector of selectors) {
      assert.equal(await evaluate(`getComputedStyle(${query(selector)}).fontWeight`), '400', selector);
    }
  };
  const buttonColors = selector => evaluate(`(() => {
    const {backgroundColor,color,borderTopColor} = getComputedStyle(${query(selector)});
    return {backgroundColor,color,borderTopColor};
  })()`);
  const assertActionStyle = async (selector, filled = false) => {
    const {color:accent, borderTopColor:neutralBorder} = await buttonColors('#download-dir-choose');
    const {backgroundColor,color,borderTopColor} = await buttonColors(selector);
    assert.equal(backgroundColor, filled ? accent : 'rgb(255, 255, 255)', selector);
    assert.equal(color, filled ? 'rgb(255, 255, 255)' : accent, selector);
    if (filled) assert.equal(borderTopColor, accent, selector);
    else assert.notEqual(borderTopColor, neutralBorder, selector);
  };
  const assertFocusRing = async (selector, renderer = evaluate) => {
    const style = await renderer(`(() => {
      const input = ${query(selector)};
      const style = getComputedStyle(input);
      return {visible:input.matches(':focus-visible'), width:style.outlineWidth, style:style.outlineStyle};
    })()`);
    assert.deepEqual(style,{visible:true,width:'2px',style:'solid'},selector);
  };
  const focusSearch = async selector => {
    page.focus();
    await waitFor(() => evaluate(`(() => {
      const input = ${query(selector)};
      input.focus();
      return input.matches(':focus-visible');
    })()`),`${selector} focused`);
    await assertFocusRing(selector);
  };
  const withHover = async (contents, selector, check) => {
    const debuggerSession = contents.debugger;
    debuggerSession.attach();
    try {
      await debuggerSession.sendCommand('DOM.enable');
      await debuggerSession.sendCommand('CSS.enable');
      const {root} = await debuggerSession.sendCommand('DOM.getDocument');
      const {nodeId} = await debuggerSession.sendCommand('DOM.querySelector',{nodeId:root.nodeId,selector});
      assert.ok(nodeId,selector);
      await debuggerSession.sendCommand('CSS.forcePseudoState',{nodeId,forcedPseudoClasses:['hover']});
      await check();
      await debuggerSession.sendCommand('CSS.forcePseudoState',{nodeId,forcedPseudoClasses:[]});
    } finally {
      debuggerSession.detach();
    }
  };

  await waitFor(() => evaluate('!!window.agentBrowser && !!document.getElementById("profile-onboarding")').catch(() => false), 'renderer loaded');
  if (!(await invoke('state')).profile) {
    await waitFor(() => visible('#profile-onboarding[open]'), 'first-run dialog').catch(async error => {
      const diagnostic = await evaluate('({toast:document.getElementById("toast")?.textContent, dialog:document.getElementById("profile-onboarding").open, ready:document.readyState})');
      console.error('First-run renderer:', diagnostic, (await invoke('state')).needsProfileOnboarding);
      throw error;
    });
    assert.ok(await visible('#profile-onboarding .onboarding-brand'));
    assert.equal(await evaluate('getComputedStyle(document.getElementById("profile-onboarding"),"::backdrop").backdropFilter'), 'blur(8px)');
    assert.equal(await sameRow('#onboarding-local','#onboarding-exit'), false);
    assert.equal(await evaluate('document.activeElement.id'), 'onboarding-profile-name');
    await screenshot('onboarding');
    assert.ok(await visible('#profile-onboarding[open]'), 'dialog remains open after capture');
    await key('Escape');
    assert.ok(await visible('#profile-onboarding[open]'), 'Escape leaves first-run dialog open');
    await fill('#onboarding-profile-name', 'Browser fixture');
    failNext = 'profile.create';
    await key('Enter');
    await waitFor(() => visible('#onboarding-error'), 'first-run error visible');
    assert.equal(await evaluate('document.activeElement.id'), 'onboarding-profile-name');
    await key('Enter');
    await waitFor(() => evaluate('!document.getElementById("profile-onboarding").open'), 'profile created');
  }
  let profile = (await invoke('state')).profile;
  const originalSize = win.getContentSize();
  win.setContentSize(1280, 820);
  await open('ai-general', '#modal-token-id');
  await waitFor(() => sameRow('#modal-token-id','#modal-token-secret'), 'wide Modal fields');
  page.setZoomFactor(2);
  await waitFor(async () => !(await sameRow('#modal-token-id','#modal-token-secret')), 'stacked Modal fields at high zoom');
  assert.ok(await evaluate(`(() => {
    const editor = ${query('#modal-credential-editor')}.getBoundingClientRect();
    return ['#modal-token-id','#modal-token-secret'].every(selector => {
      const input = document.querySelector(selector).getBoundingClientRect();
      return input.width > 0 && input.left >= editor.left && input.right <= editor.right;
    });
  })()`));
  page.setZoomFactor(1);

  const expectText = (selector, value) => waitFor(() => evaluate(`${query(selector)}.textContent === ${JSON.stringify(value)}`), selector);
  const editCredential = '#service-credential-menu [role=menuitem]:first-child';
  const clearCredential = '#service-credential-menu .menu-danger';
  await expectText('#modal-sandbox-badge', '已开启（.env）');
  await fill('#modal-token-id', 'ak-local-fixture-id42');
  await click('#modal-save');
  await expectText('#modal-token-id-preview', '••••••••id42');
  await expectText('#modal-token-secret-preview', '来自 .env');
  await click('#modal-more');
  await click(editCredential);
  assert.equal(await evaluate(`${query('#modal-token-id')}.value`), '');
  await fill('#modal-token-secret','as-local-fixture-sec7');
  failNext = 'ai.prefs.setModal';
  await click('#modal-save');
  await waitFor(() => evaluate(`!${query('#modal-save')}.disabled && ${query('#toast')}.textContent.includes("Fixture failure")`), 'Modal save failed');
  assert.equal(await evaluate(`${query('#modal-token-secret')}.value`), 'as-local-fixture-sec7');
  await click('#modal-save');
  await expectText('#modal-token-secret-preview', '••••••••sec7');
  assert.equal(await evaluate(`${query('#modal-token-secret')}.value`), '');
  const modalPrefs = JSON.stringify((await invoke('state')).browserPrefs);
  for (const raw of ['ak-local-fixture-id42','as-local-fixture-sec7','ak-fixture-env-id','as-fixture-env-secret']) assert.ok(!modalPrefs.includes(raw));
  await screenshot('service-credentials');
  await click('#modal-more');
  await click(editCredential);
  await fill('#modal-token-secret','discard-this-input');
  await click('#modal-cancel');
  await expectText('#modal-token-secret-preview', '••••••••sec7');
  assert.equal(await evaluate('document.activeElement.id'), 'modal-more');
  await click('#modal-more');
  await key('Escape');
  assert.equal(await visible('#service-credential-menu'), false);
  assert.equal(await evaluate('document.activeElement.id'), 'modal-more');
  await click('#modal-more');
  await click(clearCredential);
  await waitFor(() => visible('#settings-confirm[open]'), 'clear Modal confirmation');
  assert.equal(await evaluate('document.activeElement.id'), 'settings-confirm-cancel');
  await click('#settings-confirm-cancel');
  await evaluate('new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))');
  assert.ok(await visible('#modal-preview'));
  await click('#modal-more');
  await click(clearCredential);
  await waitFor(() => visible('#settings-confirm[open]'), 'Modal confirmation reopened');
  await click('#settings-confirm-action');
  await waitFor(() => visible('#modal-token-id'), 'Modal editor after clearing');
  await expectText('#modal-sandbox-badge', '已开启（.env）');

  const chooseProvider = async name => {
    await click('#search-provider-trigger');
    await click(`#search-provider-menu [data-value="${name}"]`);
  };
  await fill('#search-provider-apikey','tavily-credential-fixture-srch');
  await click('#search-provider-save');
  await expectText('#search-provider-key-preview','••••••••srch');
  await invoke('browser.prefs.setSearchProvider',{provider:'bocha',apiKey:'bocha-credential-fixture-bch7',enabled:false});
  await invoke('browser.prefs.setSearchProvider',{provider:'tavily',enabled:true});
  await expectText('#search-provider-badge','Tavily 已开启');
  await click('#search-provider-more');
  await screenshot('service-credential-menu');
  await click(editCredential);
  await fill('#search-provider-apikey','discard-on-provider-change');
  await chooseProvider('bocha');
  await expectText('#search-provider-key-preview','••••••••bch7');
  assert.equal(await evaluate(`${query('#search-provider-apikey')}.value`), '');
  await click('#search-provider-more');
  await click(clearCredential);
  await click('#settings-confirm-action');
  await waitFor(() => visible('#search-provider-apikey'), 'inactive provider cleared');
  assert.equal((await invoke('state')).browserPrefs.searchProviderEnabled, true);
  await chooseProvider('tavily');
  await expectText('#search-provider-key-preview','••••••••srch');
  await click('#search-provider-more');
  await click(clearCredential);
  await click('#settings-confirm-action');
  await expectText('#search-provider-badge','默认网页解析');
  await waitFor(() => visible('#search-provider-apikey'), 'active provider cleared');
  await chooseProvider('searxng');
  assert.ok(await visible('#search-provider-baseurl'));
  assert.equal(await visible('#search-provider-more'), false);
  await fill('#search-provider-baseurl','https://searx.fixture.test');
  await click('#search-provider-save');
  await waitFor(async () => (await invoke('state')).browserPrefs.searchProviderBaseUrl === 'https://searx.fixture.test', 'SearXNG address saved');
  await invoke('browser.prefs.setSearchProvider',{provider:'tavily',enabled:false,baseUrl:''});
  win.setContentSize(...originalSize);

  await open('profiles', '#section-profiles');
  await assertRegular('.settings-nav h1','.settings-nav button.selected','#section-profiles .config-top h3','#profile-toggle');
  const profileButtons = ['#profile-incognito-btn','#profile-add-btn'];
  await assertActionStyle('#profile-add-btn');
  const profileButtonSizes = () => evaluate(`[${profileButtons.map(query).join(',')}].map(button => ({
    width: button.offsetWidth, height: button.offsetHeight,
    fits: button.scrollWidth <= button.clientWidth
  }))`);
  const wideProfileButtonSizes = await profileButtonSizes();
  assert.deepEqual(wideProfileButtonSizes[0],wideProfileButtonSizes[1]);
  assert.ok(wideProfileButtonSizes[0].fits);
  assert.ok(await sameRow(...profileButtons));
  await evaluate(`${query('#section-profiles')}.style.inlineSize = '200px'`);
  const narrowProfileButtonSizes = await profileButtonSizes();
  assert.deepEqual(narrowProfileButtonSizes[0],narrowProfileButtonSizes[1]);
  assert.ok(narrowProfileButtonSizes[0].fits);
  assert.equal(await sameRow(...profileButtons),false);
  await evaluate(`${query('#section-profiles')}.style.removeProperty('inline-size')`);
  const profileMenu = '[data-record-menu=profile]';
  await click(profileMenu);
  assert.equal(await evaluate('document.activeElement.textContent'), '重命名');
  await key('Down');
  await waitFor(() => evaluate('document.activeElement.textContent === "删除身份"'), 'profile menu next action');
  await key('Escape');
  await waitFor(() => evaluate('document.activeElement.dataset.recordMenu === "profile"'), 'profile menu dismissed');
  await click(profileMenu);
  await click('#record-menu button');
  const nameInput = '.name-editor input';
  assert.ok(await visible(nameInput));
  assert.equal(await evaluate('document.querySelectorAll("dialog[open]").length'), 0);
  await fill(nameInput, '  ');
  await key('Enter');
  await waitFor(() => visible('.name-editor [role=alert]'), 'blank name feedback');
  await fill(nameInput, 'Renamed fixture');
  await click('#section-profiles h2');
  assert.equal(await evaluate(`${query(nameInput)}.value`), 'Renamed fixture');
  failNext = 'profile.update';
  await click('.name-editor [type=submit]');
  await waitFor(() => visible('.name-editor [role=alert]'), 'failed save feedback');
  assert.equal(await evaluate(`${query(nameInput)}.value`), 'Renamed fixture');
  await key('Enter');
  await waitFor(() => evaluate('!document.querySelector(".name-editor")'), 'successful rename');
  profile = (await invoke('state')).profile;
  assert.equal(profile.name, 'Renamed fixture');
  await click('#profile-add-btn');
  await key('Escape');
  await waitFor(async () => !(await visible(nameInput)), 'profile creation cancelled');

  await open('bookmarks', '#bookmarks-page');
  await waitFor(() => visible('[data-bm-folder]'), 'default folders');
  await focusSearch('#bookmark-search');
  await assertRegular('.bookmarks-sidebar-head h1','#bookmark-folder-title','.bookmark-folder-row.active button');
  assert.equal(await visible('[data-record-menu=folder]'), false);
  await click('#bookmark-folder-add');
  await fill(nameInput, 'Test folder');
  await key('Enter');
  await waitFor(() => visible('[data-record-menu=folder]'), 'folder created');
  const folders = (await invoke('bookmark.list')).folders;
  const folder = folders.find(item => item.name === 'Test folder');
  const url = `http://127.0.0.1:${server.address().port}`;
  await invoke('bookmark.save', {url, title:'Test bookmark', folderId:folder.id});
  await click(`[data-bm-folder="${folder.id}"]`);
  await waitFor(() => visible('[data-record-menu=bookmark]'), 'bookmark loaded');
  await click('[data-record-menu=folder]');
  await click('#record-menu button');
  await fill(nameInput, 'Renamed folder');
  await key('Enter');
  await waitFor(() => evaluate('document.getElementById("bookmark-folder-title").textContent==="Renamed folder"'), 'folder renamed');
  await screenshot('bookmarks');
  await click('[data-record-menu=folder]');
  await click('#record-menu button:last-child');
  await waitFor(() => visible('#settings-confirm[open]'), 'nonempty folder confirmation');
  await assertActionStyle('#settings-confirm-action', true);
  await click('#settings-confirm-cancel');
  assert.equal((await invoke('bookmark.list',{folderId:folder.id})).items.length, 1);
  await click('[data-record-menu=bookmark]');
  await click('#record-menu button');
  assert.ok(await visible('#record-menu [aria-checked=true]'));
  await assertRegular('#record-menu [aria-checked=true]');
  await key('Escape');
  await click('[data-record-menu=bookmark]');
  await click('#record-menu button:last-child');
  await waitFor(() => evaluate('!document.querySelector("[data-record-menu=bookmark]")'), 'single bookmark removed');
  await click('[data-record-menu=folder]');
  await click('#record-menu button:last-child');
  await waitFor(() => evaluate('!document.querySelector("[data-record-menu=folder]")'), 'empty folder removed');
  assert.equal(await visible('#settings-confirm[open]'), false);

  await invoke('tab.new', {url});
  await waitFor(async () => (await invoke('history.list')).items.length > 0, 'recorded visit');
  const guest = win.contentView.children.find(view => view.webContents?.getURL().startsWith(url));
  assert.ok(guest);
  await waitFor(() => !guest.webContents.isLoadingMainFrame(), 'fixture webpage finished loading');
  await key('Tab');
  await invoke('find.open',{open:true});
  const findView = win.contentView.children.find(view => view.webContents?.getURL().endsWith('/find.html'));
  assert.ok(findView);
  const findEval = source => findView.webContents.executeJavaScript(source);
  await waitFor(() => findEval('document.activeElement.id === "find-input"'), 'find input focused');
  await assertFocusRing('#find-input',findEval);
  await invoke('find.open',{open:false});
  const menuView = win.contentView.children.find(view => view.webContents?.getURL().endsWith('/browser-menu.html'));
  assert.ok(menuView);
  const menuEval = source => menuView.webContents.executeJavaScript(source);
  const menuKey = key => menuEval(`window.dispatchEvent(new KeyboardEvent('keydown',{key:${JSON.stringify(key)}}))`);
  const assertMenuBounds = async () => {
    await waitFor(() => {
      const [width,height] = win.getContentSize();
      const bounds = menuView.getBounds();
      return bounds.x >= 0 && bounds.y >= 0
        && bounds.x + bounds.width <= width && bounds.y + bounds.height <= height;
    }, 'menu view fits resized window');
    await waitFor(() => menuEval(`(() => {
      const card = document.getElementById('browser-menu');
      const rect = card.getBoundingClientRect();
      return rect.left >= 20 && innerWidth - rect.right >= 20
        && rect.top >= 16 && innerHeight - rect.bottom >= 24
        && card.scrollWidth <= card.clientWidth;
    })()`), 'menu card leaves room for its shadow');
  };
  await click('#settings-toggle');
  await waitFor(() => menuView.getVisible(), 'browser menu opened');
  await assertMenuBounds();
  assert.ok(await menuEval(`(() => {
    const icons = [...document.querySelectorAll('.browser-menu-label svg[aria-hidden=true]')];
    const iconBounds = icons.map(icon => icon.getBoundingClientRect());
    const shortcuts = [...document.querySelectorAll('kbd')].map(key => key.getBoundingClientRect().right);
    const card = document.getElementById('browser-menu');
    return icons.length === 11 && iconBounds.every(rect => rect.width === 16 && rect.left === iconBounds[0].left)
      && shortcuts.every(right => right === shortcuts[0])
      && card.scrollHeight === card.clientHeight && getComputedStyle(card).boxShadow.includes('0px 4px 12px');
  })()`));
  await menuKey('Home');
  assert.equal(await menuEval('document.activeElement.dataset.action'), 'new-tab');
  await menuKey('ArrowDown');
  assert.equal(await menuEval('document.activeElement.dataset.action'), 'new-incognito-window');
  await waitFor(() => menuEval('!document.querySelector("[data-zoom=in]").disabled'), 'zoom controls enabled');
  await menuEval('document.querySelector("[data-zoom=in]").click()');
  await waitFor(() => menuEval('document.getElementById("menu-zoom-val").textContent !== "100%"'), 'menu zoom increased');
  await menuEval('document.querySelector("[data-zoom=reset]").click()');
  await waitFor(() => menuEval('document.getElementById("menu-zoom-val").textContent === "100%"'), 'menu zoom reset');
  await menuKey('Escape');
  await waitFor(() => !menuView.getVisible(), 'Escape closes browser menu');
  win.setContentSize(980, 640);
  await click('#settings-toggle');
  await waitFor(() => menuView.getVisible(), 'browser menu opens at minimum window size');
  await assertMenuBounds();
  // Exercise overflow below the application's supported minimum window height.
  await menuEval('document.getElementById("browser-menu").style.maxHeight="308px"');
  await waitFor(() => menuEval('document.getElementById("browser-menu").scrollHeight > document.getElementById("browser-menu").clientHeight'), 'menu scrolls in a short viewport');
  await menuKey('End');
  assert.ok(await menuEval(`(() => {
    const last = document.activeElement;
    return last.dataset.action === 'settings-browser'
      && last.getBoundingClientRect().bottom <= document.getElementById('browser-menu').getBoundingClientRect().bottom;
  })()`));
  await menuEval('document.getElementById("browser-menu").style.removeProperty("max-height")');
  await menuKey('Escape');
  await waitFor(() => !menuView.getVisible(), 'scrolled browser menu dismissed');
  await click('#settings-toggle');
  await waitFor(() => menuView.getVisible(), 'browser menu reopened');
  await menuEval('document.elementFromPoint(10,10).dispatchEvent(new PointerEvent("pointerdown",{bubbles:true}))');
  await waitFor(() => !menuView.getVisible(), 'shadow gutter closes browser menu');

  await open('history', '#history-page');
  await waitFor(() => visible('[data-record-menu=history]'), 'history rows');
  await focusSearch('#browser-history-search');
  await assertRegular('#history-page h1','#history-page .history-day-group','.history-subtab.active');
  win.setContentSize(980, 640);
  await invoke('side',{open:true});
  await waitFor(() => evaluate('document.body.classList.contains("side")'), 'narrow workspace');
  await click('[data-record-menu=history]');
  assert.ok(await evaluate(`(()=>{
    const history=document.getElementById('history-page');
    const menu=document.getElementById('record-menu').getBoundingClientRect();
    return history.clientWidth<620&&history.scrollWidth<=history.clientWidth&&menu.left>=0&&menu.right<=innerWidth&&menu.top>=0&&menu.bottom<=innerHeight;
  })()`));
  await screenshot('history');
  await click('#record-menu button');
  await waitFor(() => evaluate('!document.querySelector("[data-record-menu=history]")'), 'single visit removed');
  await invoke('side',{open:false});
  win.setContentSize(1280, 820);

  const browserSession = session.fromPartition(profile.partitionName);
  await browserSession.cookies.set({url, name:'fixture', value:'kept until confirmed'});
  await invoke('login.save', {origin:url, username:'fixture', password:'fixture-only-password'});
  await open('browser', '#clear-data-open');
  await assertRegular('#section-browser .settings-heading h2','#search-engine-title','#clear-data-open strong');
  const contrastRatios = await evaluate(`(() => {
    const luminance = color => color.match(/\\d+/g).slice(0,3).map(Number).map(channel => {
      const value = channel / 255;
      return value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4;
    }).reduce((sum, value, i) => sum + value * [.2126,.7152,.0722][i],0);
    return [['#section-browser .settings-heading p','.settings-page'], ['#section-browser .config-card > p','.config-card']].map(([text,surface]) => {
      const element = document.querySelector(text);
      const values = [luminance(getComputedStyle(element).color), luminance(getComputedStyle(element.closest(surface)).backgroundColor)];
      return (Math.max(...values) + .05) / (Math.min(...values) + .05);
    });
  })()`);
  assert.ok(contrastRatios.every(ratio => ratio >= 4.5),`Settings description contrast: ${contrastRatios.join(', ')}`);
  const searchTrigger = '#search-engine-trigger', searchMenu = '#search-engine-menu';
  const searchTemplate = '#search-engine-custom', searchSave = '#search-engine-save';
  await assertActionStyle(searchSave);
  await evaluate(`${query(searchTrigger)}.focus()`);
  await key('Down');
  await waitFor(() => visible(searchMenu), 'search engine menu opened with keyboard');
  assert.equal(await evaluate(`${query(searchMenu + ' [aria-checked=true]')}.dataset.value`),'bing');
  await key('Escape');
  await waitFor(() => evaluate(`document.activeElement === ${query(searchTrigger)} && ${query(searchMenu)}.hidden`), 'search engine menu dismissed');
  await click(searchTrigger);
  await key('End');
  await waitFor(() => evaluate('document.activeElement.dataset.value === "custom"'), 'custom template option focused');
  await key('Enter');
  await waitFor(() => visible(searchTemplate), 'custom search template shown');
  const invalidTemplate = url + '/search';
  await fill(searchTemplate,invalidTemplate);
  await invoke('browser.prefs.setSearchEngine',{engine:'google',customUrl:''});
  await waitFor(() => evaluate(`${query('#search-engine-badge')}.textContent === 'Google'`), 'background search settings refreshed');
  assert.equal(await evaluate(`${query(searchTemplate)}.value`),invalidTemplate);
  assert.equal(await evaluate(`${query('#search-engine-label')}.textContent`),'自定义模板');
  await click(searchSave);
  await waitFor(() => evaluate(`${query('#toast')}.textContent.includes('{query}') && !${query(searchSave)}.disabled`), 'invalid search template rejected');
  assert.equal(await evaluate(`${query(searchTemplate)}.value`),invalidTemplate);
  assert.equal((await invoke('state')).browserPrefs.engine,'google');
  const customUrl = url + '/search?q={query}';
  await fill(searchTemplate,customUrl);
  await click(searchSave);
  await waitFor(() => evaluate(`${query('#search-engine-badge')}.textContent === '自定义' && !${query(searchSave)}.disabled`), 'custom search engine saved');
  const savedSearch = (await invoke('state')).browserPrefs;
  assert.equal(savedSearch.engine,'custom');
  assert.equal(savedSearch.customUrl,customUrl);
  await open('profiles', '#section-profiles');
  await open('browser', searchTrigger);
  assert.equal(await evaluate(`${query(searchTemplate)}.value`),customUrl);
  assert.ok(await sameRow(searchTrigger,searchSave));
  await evaluate(`${query('#section-browser')}.style.inlineSize = '230px'`);
  assert.equal(await sameRow(searchTrigger,searchSave),false);
  await click(searchTrigger);
  assert.ok(await evaluate(`(() => {
    const menu = ${query(searchMenu)}, bounds = menu.getBoundingClientRect();
    const row = menu.closest('.browser-pref-row').getBoundingClientRect();
    return bounds.left >= row.left && bounds.right <= row.right && bounds.bottom <= innerHeight
      && menu.scrollWidth <= menu.clientWidth;
  })()`));
  await evaluate(`${query('#section-browser')}.style.removeProperty('inline-size')`);
  await screenshot('search-engine');
  await evaluate(`${query(searchTemplate)}.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true}))`);
  assert.equal(await visible(searchMenu),false);
  await screenshot('settings-type');
  await click('#clear-data-open');
  assert.ok(await visible('#clear-data-dialog[open]'));
  const checkedRange = '#clear-data-dialog input[name=range]:checked+span';
  await assertRegular('#clear-data-title','#clear-data-dialog legend',checkedRange,'#clear-data-run');
  await assertActionStyle('#clear-data-run', true);
  assert.notEqual(
    await evaluate(`getComputedStyle(${query(checkedRange)}).backgroundColor`),
    await evaluate(`getComputedStyle(${query('#clear-data-dialog input[name=range]:not(:checked)+span')}).backgroundColor`)
  );
  assert.equal(await evaluate('getComputedStyle(document.getElementById("clear-data-dialog"),"::backdrop").backdropFilter'), 'none');
  await screenshot('clear-data');
  await evaluate('document.querySelectorAll("#clear-data-form input[type=checkbox]:checked").forEach(input=>input.click())');
  assert.equal(await evaluate('document.getElementById("clear-data-run").disabled'), true);
  assert.ok(Number(await evaluate('getComputedStyle(document.getElementById("clear-data-run")).opacity')) < 1);
  await click('#clear-data-form [name=cookies]');
  await click('#clear-data-form [value=hour]');
  await click('#clear-data-cancel');
  assert.equal((await browserSession.cookies.get({name:'fixture'})).length, 1);
  await click('#clear-data-open');
  failNext = 'browser.clearData';
  await click('#clear-data-run');
  await waitFor(() => visible('#clear-data-error'), 'failed clear feedback');
  assert.equal(await evaluate('document.querySelector("#clear-data-form [name=cookies]").checked'), true);
  await click('#clear-data-run');
  await waitFor(() => evaluate('!document.getElementById("clear-data-dialog").open'), 'cleared data');
  assert.equal((await browserSession.cookies.get({name:'fixture'})).length, 0);
  assert.equal((await invoke('login.list')).items.length, 1);
  await waitForToast();

  await open('autofill', '#autofill-passwords-link');
  await assertRegular('#section-autofill h2','#autofill-open-passwords','#autofill-passwords-link strong',
    '#save-password-title','#autofill-password-title','#section-autofill .config-top h3');
  await assertActionStyle('#autofill-open-passwords');
  await screenshot('autofill-settings');
  await click('#autofill-passwords-link');
  await waitFor(() => visible('#passwords-list .browser-record-title'), 'password manager');
  await focusSearch('#passwords-search');
  await assertRegular('#passwords-page h1','#passwords-list .browser-record-title');
  await click('#password-add-btn');
  await assertRegular('#password-dialog[open] h3');
  await assertActionStyle('#password-dialog [type=submit]');
  await click('#pw-dialog-cancel');
  const promptView = win.contentView.children.find(view => view.webContents?.getURL().endsWith('/password-prompt.html'));
  assert.ok(promptView);
  const passwordPrompt = promptView.webContents;
  const promptEval = source => passwordPrompt.executeJavaScript(source);
  const promptClick = selector => promptEval(`${query(selector)}.click()`);
  const passwordSaveStyle = () => promptEval(`(() => {
    const style = getComputedStyle(document.getElementById('pw-save'));
    return {background:style.backgroundColor, color:style.color};
  })()`);
  const loginURL = `${url}/login`;
  const previousTab = (await invoke('state')).active;
  const loginTab = await invoke('tab.new',{url:loginURL});
  let loginPage;
  await waitFor(() => {
    loginPage = win.contentView.children.find(view => view.webContents?.getURL() === loginURL)?.webContents;
    return loginPage && !loginPage.isLoadingMainFrame();
  },'local login page ready');
  const promptUsername = 'password-prompt-fixture';
  const submitLogin = async (password, expectedAction) => {
    if (loginPage.getURL() !== loginURL) await loginPage.loadURL(loginURL);
    await loginPage.executeJavaScript(`(() => {
      const form = document.querySelector('form');
      form.elements.username.value = ${JSON.stringify(promptUsername)};
      form.elements.password.value = ${JSON.stringify(password)};
      form.requestSubmit();
    })()`);
    await waitFor(() => promptView.getVisible(), 'password prompt visible after login');
    await waitFor(() => promptEval(`document.getElementById('pw-save').textContent === ${JSON.stringify(expectedAction)}
      && document.getElementById('pw-password').value === ${JSON.stringify(password)}`),'password prompt updated for the current submission');
  };
  const promptClosed = () => waitFor(() => !promptView.getVisible(),'password prompt closed');
  const initialPassword = 'fixture-password-first';
  const updatedPassword = 'fixture-password-updated';
  await submitLogin(initialPassword,'保存');
  assert.equal(await promptEval('document.getElementById("pw-origin").textContent'),url);
  assert.equal(await promptEval('document.getElementById("pw-password").type'),'password');
  assert.equal(await promptEval('document.getElementById("pw-username").value'),promptUsername);
  assert.ok(await promptEval(`(() => {
    const rect = id => document.getElementById(id).getBoundingClientRect();
    const form = rect('pw-form'), title = rect('pw-title'), close = rect('pw-close');
    const username = rect('pw-username'), password = rect('pw-password');
    const buttons = ['pw-never','pw-dismiss','pw-save'].map(rect);
    const shadow = getComputedStyle(document.getElementById('pw-form')).boxShadow;
    return form.left >= 20 && form.top >= 16 && innerWidth - form.right >= 20 && innerHeight - form.bottom >= 24
      && close.right === username.right && close.top < title.bottom && title.top < close.bottom
      && username.left === password.left && username.width === password.width && username.height === password.height
      && buttons.every(button => button.height === 30 && button.top === buttons[0].top)
      && shadow.includes('0px 1px 3px') && shadow.includes('0px 4px 12px');
  })()`));
  const passwordSave = await passwordSaveStyle();
  assert.deepEqual(passwordSave,{background:(await buttonColors('#download-dir-choose')).color,color:'rgb(255, 255, 255)'});
  await withHover(passwordPrompt,'.pw-save-btn',async () => {
    await waitFor(async () => (await passwordSaveStyle()).background !== passwordSave.background,'password save hover');
  });
  passwordPrompt.focus();
  await promptEval('document.getElementById("pw-username").focus()');
  await assertFocusRing('#pw-username',promptEval);
  passwordPrompt.sendInputEvent({type:'keyDown',keyCode:'Tab'});
  passwordPrompt.sendInputEvent({type:'keyUp',keyCode:'Tab'});
  await waitFor(() => promptEval('document.activeElement.id === "pw-password"'),'Tab reaches password field');
  await assertFocusRing('#pw-password',promptEval);
  await promptClick('#pw-save');
  await promptClosed();
  const savedPromptLogin = (await invoke('login.list',{query:promptUsername})).items[0];
  assert.ok(savedPromptLogin);
  assert.ok((await invoke('login.reveal',{id:savedPromptLogin.id})) === initialPassword,'prompt saved the submitted password');

  await submitLogin(updatedPassword,'更新');
  assert.match(await promptEval('document.getElementById("pw-title").textContent'),/更新/);
  await promptClick('#pw-save');
  await promptClosed();
  const updatedLogins = (await invoke('login.list',{query:promptUsername})).items;
  assert.deepEqual(updatedLogins.map(login => login.id),[savedPromptLogin.id]);
  assert.ok((await invoke('login.reveal',{id:savedPromptLogin.id})) === updatedPassword,'prompt updated the existing password');

  for (const [index, selector] of ['#pw-dismiss','#pw-close','Escape'].entries()) {
    await submitLogin(`fixture-password-dismiss-${index}`,'更新');
    if (selector === 'Escape') {
      passwordPrompt.focus();
      passwordPrompt.sendInputEvent({type:'keyDown',keyCode:'Escape'});
      passwordPrompt.sendInputEvent({type:'keyUp',keyCode:'Escape'});
    } else await promptClick(selector);
    await promptClosed();
    assert.ok((await invoke('login.reveal',{id:savedPromptLogin.id})) === updatedPassword,`${selector} leaves the saved password intact`);
  }
  await submitLogin('fixture-password-never','更新');
  await promptClick('#pw-never');
  await promptClosed();
  const excludedOrigin = (await invoke('login.list')).neverList.find(item => item.origin === url);
  assert.ok(excludedOrigin);
  await invoke('login.remove',{id:excludedOrigin.id});
  await invoke('login.remove',{id:savedPromptLogin.id});
  await invoke('tab.close',{id:loginTab});
  await invoke('tab.select',{id:previousTab});
  page.focus();

  const downloadChoose = '#download-dir-choose';
  const downloadPath = '#download-dir-value';
  await open('downloads', downloadChoose);
  const {defaultDownloadDir} = (await invoke('state')).browserPrefs;
  const readDownloadPath = () => evaluate(`${query(downloadPath)}.textContent`);
  await waitFor(async () => (await readDownloadPath()) === defaultDownloadDir, 'system download path');
  await assertRegular('#section-downloads h2','#download-ask-title','#section-downloads .config-top h3',
    '#section-downloads .settings-option-info h3',downloadPath,downloadChoose);
  assert.ok(await sameRow(downloadPath,downloadChoose));
  const downloadButtonColors = await buttonColors(downloadChoose);
  assert.equal(downloadButtonColors.borderTopColor, 'rgb(229, 233, 237)');
  assert.equal(await evaluate(`${query(downloadChoose)}.closest('article').querySelectorAll('button').length`), 1);
  await screenshot('download-settings');

  const showOpenDialog = dialog.showOpenDialog;
  const chosenDir = join(directory,'custom-downloads');
  const pickerOptions = [];
  dialog.showOpenDialog = async (parent, options) => {
    assert.equal(parent, win);
    pickerOptions.push(options);
    return pickerOptions.length === 1
      ? {canceled:false,filePaths:[chosenDir]}
      : {canceled:true,filePaths:[]};
  };
  try {
    await click(downloadChoose);
    await waitFor(async () => (await readDownloadPath()) === chosenDir, 'download path updated after picking a folder');
    assert.deepEqual(pickerOptions[0].properties, ['openDirectory','createDirectory']);
    assert.equal(pickerOptions[0].defaultPath, defaultDownloadDir);
    assert.equal((await invoke('state')).browserPrefs.downloadDir, chosenDir);
    await click(downloadChoose);
    await waitFor(() => pickerOptions.length === 2, 'directory picker reopened');
    assert.equal(pickerOptions[1].defaultPath, chosenDir);
    assert.equal((await invoke('state')).browserPrefs.downloadDir, chosenDir);
    assert.equal(await readDownloadPath(), chosenDir);
    assert.equal(await visible('dialog[open]'), false);
  } finally {
    dialog.showOpenDialog = showOpenDialog;
  }

  const fits = selector => evaluate(`(() => {
    const element = ${query(selector)};
    return element.clientWidth > 0 && element.clientWidth <= 760 && element.scrollWidth <= element.clientWidth;
  })()`);
  await open('models', '#model-add');
  await assertActionStyle('#model-add');
  await click('#model-add');
  await assertActionStyle('#model-form [type=submit]');
  await assertRegular('#model-form-title','#model-form legend');
  assert.ok(await fits('#model-form'));
  assert.ok(await sameRow('#model-name','#model-base'));
  assert.ok(await sameRow('#model-context','#model-reasoning-trigger'));
  const modelURL = url + '/v1';
  await fill('#model-name','Model fixture');
  await fill('#model-base',modelURL);
  await fill('#model-name-id','fixture-model');
  await fill('#model-key','fixture-only-key');
  await click('#model-form [type=submit]');
  await waitFor(() => visible('[data-model-edit]'), 'model saved');
  const model = (await invoke('state')).settings.models.find(item => item.name === 'Model fixture');
  assert.equal(model.baseURL, modelURL);
  await click('[data-model-edit]');
  await waitFor(() => evaluate(`${query('#model-key')}.value === 'fixture-only-key'`), 'model key loaded');
  await fill('#model-key','');
  await waitForToast();
  await screenshot('model');
  const narrow = async () => {
    win.setContentSize(980,640);
    await invoke('side',{open:true});
    await waitFor(() => evaluate('document.querySelector(".settings-content").clientWidth < 560'), 'narrow settings column');
  };
  const wide = async () => {
    await invoke('side',{open:false});
    win.setContentSize(1280,820);
    await waitFor(() => evaluate('document.querySelector(".settings-content").clientWidth >= 760'), 'wide settings column');
  };
  await narrow();
  assert.equal(await sameRow('#model-name','#model-base'), false);
  assert.equal(await sameRow('#model-context','#model-reasoning-trigger'), false);
  assert.ok(await fits('#section-models'));
  await fill('#model-name','Edited model fixture');
  await click('#model-form [type=submit]');
  await waitFor(async () => (await invoke('state')).settings.models.some(item => item.name === 'Edited model fixture'), 'model edit saved');
  assert.equal(await invoke('model.key.get',{id:model.id}), 'fixture-only-key');
  await wide();

  await open('mcp', '#mcp-add');
  await assertActionStyle('#mcp-add');
  await click('#mcp-add');
  await assertRegular('#mcp-list .config-top h3','#mcp-form h3','#mcp-form legend');
  assert.ok(await fits('#mcp-form'));
  assert.ok(await sameRow('#mcp-name','#mcp-type-trigger'));
  assert.ok(await sameRow('#mcp-enabled','#mcp-form [type=submit]'));
  assert.ok(await visible('#mcp-stdio'));
  await click('#mcp-type-trigger');
  await click('#mcp-type-menu [data-value=http]');
  assert.ok(await visible('#mcp-http'));
  assert.equal(await visible('#mcp-stdio'), false);
  await waitForToast();
  await screenshot('mcp');
  await narrow();
  assert.equal(await sameRow('#mcp-name','#mcp-type-trigger'), false);
  assert.ok(await fits('#mcp-form'));
  await screenshot('mcp-narrow');
  const mcpURL = url + '/mcp/' + 'remote'.repeat(50);
  await fill('#mcp-name','MCP fixture');
  await fill('#mcp-url',mcpURL);
  const headers = {'X-Fixture':'fixture-only-header'};
  await fill('#mcp-secrets',JSON.stringify(headers));
  await click('#mcp-form [type=submit]');
  await waitFor(() => visible('[data-mcp-edit]'), 'MCP service saved');
  const mcp = (await invoke('state')).settings.mcp.find(item => item.name === 'MCP fixture');
  assert.equal(mcp.url, mcpURL);
  assert.equal(mcp.type, 'http');
  assert.equal(mcp.enabled, false);
  assert.deepEqual(await invoke('mcp.secrets.get',{id:mcp.id}),headers);
  assert.ok(await fits(`[data-mcp-card="${mcp.id}"]`));
  const longCommand=join(directory,'tools','directory'.repeat(22),'server.exe');
  const stdio = await invoke('mcp.save',{value:{name:'Stdio fixture',type:'stdio',command:longCommand,enabled:false}});
  const stdioCard = `[data-mcp-card="${stdio}"]`;
  await waitFor(() => visible(stdioCard), 'narrow stdio card');
  assert.ok(await fits(stdioCard));
  assert.equal(await evaluate(`${query(stdioCard + ' > .meta')}.textContent`),longCommand);
  await invoke('mcp.remove',{id:stdio});
  await wide();

  const figma = '[data-mcp-card="builtin-figma"]';
  await click(`${figma} [data-builtin-credential-edit]`);
  await fill('#builtin-token','fixture-only-figma-token');
  await click('#builtin-credential-form [type=submit]');
  const figmaToggle = `${figma} [data-mcp-toggle]`;
  await waitFor(() => evaluate(`!${query(figmaToggle)}.disabled`), 'Figma credential saved');
  await click(figmaToggle);
  await waitFor(() => visible(`${figma} summary`), 'Figma tools listed');
  assert.ok(await sameRow(`${figma} summary`,figmaToggle));
  await waitForToast();
  await screenshot('mcp-cards');
  await click(`${figma} summary`);
  assert.ok(await visible(`${figma} details[open]`));
  assert.ok(await evaluate(`(() => {
    const card = ${query(figma)};
    const details = card.querySelector('details');
    return details.offsetWidth === card.querySelector('.mcp-card-footer').offsetWidth
      && details.textContent.includes('figma_list_frames');
  })()`));
  assert.equal(await sameRow(`${figma} summary`,figmaToggle),false);
  await open('tools','#tools-search');
  await focusSearch('#tools-search');
  await key('Tab');
  await waitFor(() => evaluate('document.activeElement.id === "tools-source"'),'Tab focuses the source selector');
  await assertFocusRing('#tools-source');
  await key('Down');
  await waitFor(() => visible('#tools-source-menu.ui-picker-menu'),'tool source menu opened by keyboard');
  await key('End');
  await key('Enter');
  await waitFor(() => evaluate('document.querySelector("#tools-source .source-label").textContent === "MCP 工具"'),'source filter selected');
  assert.ok(await evaluate('[...document.querySelectorAll("#tool-list .badge")].some(badge => badge.textContent.includes("Figma"))'));
  await click('#tools-source');
  await click('#tools-source-menu [data-source=all]');
  assert.equal(await evaluate('document.querySelectorAll("#tool-list .tool-card").length'),5);
  await click('#tools-page-size');
  await waitFor(() => visible('#tools-page-size-menu.ui-picker-menu'),'tool page size menu opened by mouse');
  await key('Escape');
  await waitFor(async () => !(await visible('#tools-page-size-menu')),'Escape closes the page size menu');
  await click('#tools-page-size');
  await click('#tools-page-size-menu [data-page-size="10"]');
  assert.equal(await evaluate('document.querySelectorAll("#tool-list .tool-card").length'),10);
  await open('mcp',figmaToggle);
  await click(figmaToggle);
  await open('profiles', '#section-profiles');
  await click('#profile-add-btn');
  await fill(nameInput, 'Disposable profile');
  await key('Enter');
  await waitFor(async () => (await invoke('state')).profile?.name === 'Disposable profile', 'second identity created and selected');
  const disposable = (await invoke('state')).profile;
  await open('profiles', '#section-profiles');
  await click(`[data-record-menu=profile][data-record-id="${disposable.id}"]`);
  await click('#record-menu button:last-child');
  assert.ok(await visible('#settings-confirm[open]'));
  await click('#settings-confirm-action');
  await waitFor(async () => (await invoke('state')).profile?.id === profile.id, 'identity deletion returns to previous profile');
  assert.equal((await invoke('login.list')).items.length, 1);
  await screenshot('profiles');
  await click('#profile-incognito-btn');
  let privateWindow;
  await waitFor(() => {
    privateWindow = BrowserWindow.getAllWindows().find(item => item.webContents.getURL().endsWith('index.html?incognito=1'));
    return privateWindow;
  }, 'incognito window opened from profile settings');
  assert.equal((await invoke('state')).profile?.id,profile.id);
  const privatePage = privateWindow.webContents;
  const privateEval = source => privatePage.executeJavaScript(source);
  await waitFor(() => privateEval('!!document.querySelector(".incognito-window .tab.active")').catch(() => false),'incognito tab rendered');
  await privateEval('document.querySelector("#new-tab").click()');
  await waitFor(() => privateEval('!!document.querySelector(".tab:not(.active)")'),'second incognito tab rendered');
  const tabBackground = selector => privateEval(`getComputedStyle(${query(selector)}).backgroundColor`);
  assert.equal(await tabBackground('.tab:not(.active)'),'rgba(0, 0, 0, 0)');
  assert.equal(await tabBackground('.tab.active'),'rgb(41, 42, 45)');
  await withHover(privatePage,'.tab:not(.active)',async () => {
    assert.equal(await tabBackground('.tab:not(.active)'),'rgb(53, 54, 58)');
  });
  privateWindow.close();
  await waitFor(() => privateWindow.isDestroyed(), 'incognito window closed');
  console.log('Browser UI smoke passed: service credentials, search engine, profiles, first-run recovery, Model/MCP layout, browsing data, passwords, and downloads.');
  clearTimeout(deadline);
  server.close();
  app.quit();
})().catch(error => {
  console.error(error);
  clearTimeout(deadline);
  server.close();
  app.exit(1);
});
