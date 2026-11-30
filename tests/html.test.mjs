import test from 'node:test';
import assert from 'node:assert/strict';
import {escapeHTML} from '../dist/ui/html.js';

test('HTML escaping protects markup and quoted attributes while preserving text',()=>{
  assert.equal(escapeHTML(`<img title="a&b" onerror='alert(1)'>`),'&lt;img title=&quot;a&amp;b&quot; onerror=&#39;alert(1)&#39;&gt;');
  for(const value of [null,undefined,''])assert.equal(escapeHTML(value),'');
  assert.equal(escapeHTML('中文 / :'), '中文 / :');
  assert.equal(escapeHTML(0),'0');
});
