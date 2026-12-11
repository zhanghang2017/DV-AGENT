import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { Repository } from '../dist/desktop/repository.js';
import { PasswordManager } from '../dist/desktop/password-manager.js';

const credentials = {
  encrypt: async (v) => Buffer.from('enc:' + v).toString('base64'),
  decrypt: async (v) => Buffer.from(v, 'base64').toString().slice(4),
};

async function openRepo(t) {
  const directory = await mkdtemp(path.join(tmpdir(), 'dv-pw-'));
  const repos = [];
  t.after(async () => {
    for (const r of repos) await r.close().catch(() => {});
    await rm(directory, { recursive: true, force: true, maxRetries: 10 });
  });
  await writeFile(path.join(directory, 'models.json'), JSON.stringify([]));
  await writeFile(path.join(directory, 'browser-v2.json'), JSON.stringify({ settings: {}, conversations: [] }));
  const r = new Repository(directory, credentials);
  repos.push(r);
  await r.load();
  return r;
}

test('PasswordManager encrypts, masks list/candidates, reveals on demand, and cascades on profileDelete', async (t) => {
  const r = await openRepo(t);
  const pm = new PasswordManager(r);
  const p = await r.call('profileCreate', { name: 'Tester' });

  const saved = await pm.save(p.id, { origin: 'https://github.com/login', username: 'alice', password: 's3cr3t-password' });
  assert.equal(saved.origin, 'https://github.com');
  assert.equal(saved.username, 'alice');

  const listed = await pm.list(p.id);
  assert.equal(listed.items.length, 1);
  assert.equal(listed.items[0].password, undefined);
  assert.equal(listed.items[0].passwordEnc, undefined);

  const cand = await pm.candidates(p.id, 'https://github.com/session');
  assert.equal(cand.neverSave, false);
  assert.equal(cand.items.length, 1);
  assert.equal(cand.items[0].username, 'alice');
  assert.equal(cand.items[0].password, undefined);

  const revealed = await pm.reveal(p.id, saved.id, true);
  assert.equal(revealed.password, 's3cr3t-password');
  const listedAfter = await pm.list(p.id);
  assert.equal(listedAfter.items[0].timesUsed, 1);

  const sameStaged = await pm.stageSubmission('tab-1', p.id, { url: 'https://github.com/login', origin: 'https://github.com', username: 'alice', password: 's3cr3t-password' });
  assert.equal(sameStaged, false);

  const changedStaged = await pm.stageSubmission('tab-1', p.id, { url: 'https://github.com/login', origin: 'https://github.com', username: 'alice', password: 'new-password' });
  assert.equal(changedStaged, true);
  assert.equal(pm.takePending('tab-1')?.password, 'new-password');

  await pm.neverSave(p.id, 'https://bank.example.com/auth');
  const neverCand = await pm.candidates(p.id, 'https://bank.example.com');
  assert.equal(neverCand.neverSave, true);
  assert.equal(await pm.stageSubmission('tab-2', p.id, { origin: 'https://bank.example.com', username: 'bob', password: '123' }), false);

  await r.call('profileDelete', { id: p.id });
  assert.deepEqual(await pm.list(p.id), { items: [], neverList: [] });
});

test('clearBrowserData removes saved_logins only when passwords=true', async (t) => {
  const r = await openRepo(t);
  const pm = new PasswordManager(r);
  const p = await r.call('profileCreate', { name: 'ClearTest' });
  await pm.save(p.id, { origin: 'https://example.com', username: 'u1', password: 'p1' });

  await r.call('clearBrowserData', { profileId: p.id, since: 0, history: true, searchHistory: true, passwords: false });
  assert.equal((await pm.list(p.id)).items.length, 1);

  await r.call('clearBrowserData', { profileId: p.id, since: 0, history: false, searchHistory: false, passwords: true });
  assert.equal((await pm.list(p.id)).items.length, 0);
});
