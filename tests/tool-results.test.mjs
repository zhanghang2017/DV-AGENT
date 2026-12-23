import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';

import { ToolResults } from '../dist/desktop/tool-results.js';

test('ToolResults.read returns non-empty hit window with truncated flag when hit context exceeds small limit', async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'dv-tool-results-'));
  try {
    const store = new ToolResults(dir);
    const prefix = 'A'.repeat(300);
    const suffix = 'B'.repeat(300);
    const text = `${prefix}TARGET_KEYWORD_HERE${suffix}`;
    const saved = await store.save('chat-1', 'browser_snapshot', text);

    const res = await store.read('chat-1', saved.ref, { query: 'TARGET_KEYWORD_HERE', limit: 200 });
    assert.equal(res.matchCount, 1);
    assert.equal(res.truncated, true);
    assert.ok(res.content.length > 0 && res.content.length <= 200, `unexpected length: ${res.content.length}`);
    assert.ok(res.content.includes('TARGET_KEYWORD_HERE'), `missing keyword in: ${res.content}`);
    assert.equal(typeof res.nextOffset, 'number');
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
