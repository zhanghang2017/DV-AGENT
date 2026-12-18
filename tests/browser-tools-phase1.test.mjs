import test from 'node:test';
import assert from 'node:assert/strict';
import { BrowserTools, browserTools } from '../dist/desktop/browser-tools.js';

function makeMockEnv() {
  const calls = { main: [], child: [], mainWorld: [] };
  let url = 'https://example.test/app';
  let dialogs = [{ type: 'alert', message: 'hello', timestamp: 1 }];
  let dialogInstalled = false;

  const extractPrefix = (code) => {
    const m = code.match(/const ref = ("[^"]+") \+ '-' \+ \(i \+ 1\)/);
    return m ? JSON.parse(m[1]) : '1-f0';
  };

  const childFrame = {
    url: 'https://example.test/embed',
    executeJavaScriptInIsolatedWorld: async (_world, scripts) => {
      const code = scripts[0].code;
      calls.child.push(code);
      if (code.includes('querySelectorAll')) {
        const prefix = extractPrefix(code);
        return {
          url: 'https://example.test/embed',
          title: 'Embed',
          text: 'iframe content',
          elements: [{ ref: `${prefix}-1`, frameId: 'f1', tag: 'select', label: 'Plan' }]
        };
      }
      if (code.includes('HTMLSelectElement')) {
        return { done: true, selected: { value: 'pro', text: 'Pro Plan' } };
      }
      return { done: true };
    }
  };

  const mainFrame = {
    url,
    framesInSubtree: null,
    frames: [childFrame],
    executeJavaScriptInIsolatedWorld: async (_world, scripts) => {
      const code = scripts[0].code;
      calls.main.push(code);
      if (code.includes('querySelectorAll') && code.includes('SELECTOR')) {
        const prefix = extractPrefix(code);
        return {
          url,
          title: 'Main Page',
          text: 'main content',
          elements: [{ ref: `${prefix}-1`, tag: 'button', label: 'Open' }]
        };
      }
      if (code.includes('findAll')) {
        return calls.main.length >= 2;
      }
      return { done: true };
    }
  };
  mainFrame.framesInSubtree = [mainFrame, childFrame];

  const wc = {
    getURL: () => url,
    setURL: (next) => { url = next; },
    isDestroyed: () => false,
    mainFrame,
    executeJavaScript: async (code) => {
      calls.mainWorld.push(code);
      if (code.includes('__dvAgentDialogInstalled')) {
        dialogInstalled = true;
        return true;
      }
      if (code.includes('__dvAgentDialogs = []')) {
        const out = dialogs;
        dialogs = [];
        return out;
      }
      return null;
    },
    executeJavaScriptInIsolatedWorld: mainFrame.executeJavaScriptInIsolatedWorld
  };

  const tab = { id: 'tab-1', revision: 1, view: { webContents: wc } };
  const tabs = { get: (id) => { assert.equal(id, 'tab-1'); return tab; } };
  const tools = new BrowserTools(tabs);
  return { tools, wc, tab, calls, isDialogInstalled: () => dialogInstalled };
}

test('Phase 1 tool definitions are registered', () => {
  const names = new Set(browserTools.map(t => t.function.name));
  assert.ok(names.has('browser_wait'));
  assert.ok(names.has('browser_select_option'));
  const scrollProps = browserTools.find(t => t.function.name === 'browser_scroll').function.parameters.properties;
  assert.ok(scrollProps.direction);
  assert.ok(scrollProps.ref);
});

test('browser_read aggregates mainFrame + iframe elements, drains dialogs, and routes click/select_option to frame', async () => {
  const { tools, calls, isDialogInstalled } = makeMockEnv();
  const read = await tools.run('browser_read', {}, { tabId: 'tab-1' }, async () => {});
  assert.equal(isDialogInstalled(), true);
  assert.equal(read.title, 'Main Page');
  assert.match(read.text, /main content/);
  assert.match(read.text, /\[iframe:f1 https:\/\/example\.test\/embed\]/);
  assert.equal(read.elements.length, 2);
  assert.equal(read.dialogs.length, 1);
  assert.equal(read.dialogs[0].message, 'hello');

  const childRef = read.elements[1].ref;
  const grants = [];
  await tools.run('browser_click', { ref: childRef }, { tabId: 'tab-1' }, async (...a) => grants.push(a));
  assert.equal(grants.length, 1);
  assert.ok(calls.child.at(-1).includes(JSON.stringify(childRef)));

  const selected = await tools.run('browser_select_option', { ref: childRef, value: 'pro' }, { tabId: 'tab-1' }, async () => {});
  assert.deepEqual(selected, { done: true, selected: { value: 'pro', text: 'Pro Plan' }, url:'https://example.test/app',title:'',navigated:false });

  const containerScroll = await tools.run('browser_scroll', { ref: childRef, direction: 'down', pixels: 120 }, { tabId: 'tab-1' }, async () => {});
  assert.deepEqual(containerScroll, { scrolled: { dx: 0, dy: 120 }, ref: childRef });
  assert.ok(calls.child.at(-1).includes('e.scrollBy(0, 120)'));

  await assert.rejects(
    tools.run('browser_select_option', { ref: 'forged-ref', value: 'pro' }, { tabId: 'tab-1' }, async () => {}),
    /元素引用已失效/
  );
});

test('browser_wait supports ms delay, condition polling, timeout, and abort', async () => {
  const { tools, wc } = makeMockEnv();

  const fixed = await tools.run('browser_wait', { ms: 60 }, { tabId: 'tab-1' }, async () => {});
  assert.equal(fixed.waited, true);
  assert.equal(fixed.ms, 60);

  const ac = new AbortController();
  ac.abort(new Error('cancelled'));
  await assert.rejects(tools.run('browser_wait', { ms: 500 }, { tabId: 'tab-1' }, async () => {}, ac.signal), /cancelled/);

  wc.setURL('https://example.test/dashboard');
  const cond = await tools.run('browser_wait', { selector: '#ready', urlIncludes: '/dashboard', ms: 1000 }, { tabId: 'tab-1' }, async () => {});
  assert.equal(cond.waited, true);
  assert.equal(cond.matched.urlIncludes, '/dashboard');

  await assert.rejects(
    tools.run('browser_wait', { urlIncludes: '/never', ms: 150 }, { tabId: 'tab-1' }, async () => {}),
    /等待超时/
  );
});

test('browser_scroll supports direction and legacy pixels', async () => {
  const { tools, calls } = makeMockEnv();
  const legacy = await tools.run('browser_scroll', { pixels: 300 }, { tabId: 'tab-1' }, async () => {});
  assert.deepEqual(legacy, { scrolled: 300 });
  assert.ok(calls.main.at(-1).includes('window.scrollBy(0,300)'));

  const right = await tools.run('browser_scroll', { direction: 'right', pixels: 200 }, { tabId: 'tab-1' }, async () => {});
  assert.deepEqual(right, { scrolled: { dx: 200, dy: 0 } });
  assert.ok(calls.main.at(-1).includes('window.scrollBy(200,0)'));
});

test('browser_wait hidden checks all frames and invalid selector fails fast', async () => {
  let childChecks = 0;
  const childFrame = {
    url: 'https://example.test/embed',
    executeJavaScriptInIsolatedWorld: async (_w, scripts) => {
      const code = scripts[0].code;
      if (code.includes('invalidSelector')) {
        childChecks++;
        return { visible: childChecks < 2, hasText: false };
      }
      return {};
    }
  };
  const mainFrame = {
    url: 'https://example.test',
    frames: [childFrame],
    executeJavaScriptInIsolatedWorld: async (_w, scripts) => {
      const code = scripts[0].code;
      if (code.includes('invalidSelector')) {
        if (code.includes('bad:selector')) return { invalidSelector: 'not a valid selector' };
        return { visible: false, hasText: false };
      }
      return {};
    }
  };
  mainFrame.framesInSubtree = [mainFrame, childFrame];
  const wc = { getURL: () => 'https://example.test', isDestroyed: () => false, mainFrame };
  const tab = { id: 'tab-1', revision: 1, view: { webContents: wc } };
  const tools = new BrowserTools({ get: () => tab });

  await assert.rejects(
    tools.run('browser_wait', { selector: 'bad:selector', ms: 5000 }, { tabId: 'tab-1' }, async () => {}),
    /无效 CSS 选择器/
  );

  const hiddenRes = await tools.run('browser_wait', { selector: '.spinner', state: 'hidden', ms: 1000 }, { tabId: 'tab-1' }, async () => {});
  assert.equal(hiddenRes.waited, true);
  assert.equal(childChecks, 2);
});

test('browser_read scopes DOM traversal and text extraction to selector and collects hidden file inputs', async () => {
  const { tools, calls } = makeMockEnv();
  await tools.run('browser_read', { selector: '#dv-upload-probe' }, { tabId: 'tab-1' }, async () => {});
  const script = calls.main.find(c => c.includes('scopeSelector'));
  assert.ok(script, 'expected isolated-world script to receive scopeSelector');
  assert.ok(script.includes('const scopeSelector = "#dv-upload-probe"'));
  assert.ok(script.includes("isFileInput = el.tagName === 'INPUT'"));
  assert.ok(script.includes('scopeRoots.map'));
});

test('browser_screenshot schema accepts tabId and parseKeyCombo handles punctuation keys with precheck errors', async () => {
  const { parseKeyCombo } = await import('../dist/desktop/browser-cdp.js');
  const shotProps = browserTools.find(t => t.function.name === 'browser_screenshot').function.parameters.properties;
  assert.ok(shotProps.tabId, 'browser_screenshot schema must expose tabId');

  const ctrlEqual = parseKeyCombo('Control+Equal');
  assert.equal(ctrlEqual.modifiers, 2);
  assert.equal(ctrlEqual.code, 'Equal');

  const plusKey = parseKeyCombo('+');
  assert.equal(plusKey.key, '+');
  assert.equal(plusKey.code, 'Equal');

  const ctrlPlus = parseKeyCombo('Control++');
  assert.equal(ctrlPlus.modifiers, 2);
  assert.equal(ctrlPlus.key, '+');

  assert.throws(
    () => parseKeyCombo('Control+UnknownMagicKey'),
    (err) => err && err.code === 'INVALID_ARGUMENT' && err.executionStarted === false
  );
});
