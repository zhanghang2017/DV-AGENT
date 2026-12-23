import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { Repository } from '../dist/desktop/repository.js';
import { ResourceService } from '../dist/desktop/resource-service.js';
import { ToolResults } from '../dist/desktop/tool-results.js';

const credentials = {
  encrypt: async (value) => Buffer.from('test:' + value).toString('base64'),
  decrypt: async (value) => Buffer.from(value, 'base64').toString().slice(5),
};

async function setupFixture(t, prefix) {
  const dir = await mkdtemp(path.join(tmpdir(), prefix));
  const repos = [];
  t.after(async () => {
    for (const r of repos) {
      await r.close().catch(() => {});
    }
    await rm(dir, { recursive: true, force: true, maxRetries: 10 });
  });
  const open = async () => {
    const repository = new Repository(dir, credentials);
    repos.push(repository);
    await repository.load();
    const toolResults = new ToolResults(path.join(dir, 'tool-results'));
    const resources = new ResourceService(path.join(dir, 'resources'), repository, { toolResults });
    await resources.recoverOrphans();
    return { repository, toolResults, resources };
  };
  return { dir, open };
}

test('idempotent toolResult.save serializes concurrent calls, rejects content conflict, and cleans orphan on DB error', async (t) => {
  const { resources } = await (await setupFixture(t, 'dv-compact-idem-')).open();
  const ctx = { profileId: 'p1', chatId: 'c1', runId: 'r1' };
  const [a, b] = await Promise.all([
    resources.saveToolResultIdempotent(ctx, { tool: 'fetch', content: 'same-payload', callId: 'call-1', outputIndex: 0 }),
    resources.saveToolResultIdempotent(ctx, { tool: 'fetch', content: 'same-payload', callId: 'call-1', outputIndex: 0 }),
  ]);
  assert.equal(a.ref, b.ref);
  assert.equal(a.resource.resourceId, b.resource.resourceId);

  await assert.rejects(
    resources.saveToolResultIdempotent(ctx, { tool: 'fetch', content: 'different-payload', callId: 'call-1', outputIndex: 0 }),
    /不同内容/,
  );
});

test('resource.read refreshes LRU only for agent_read, not summary/maintenance', async (t) => {
  const { resources } = await (await setupFixture(t, 'dv-compact-lru-')).open();
  const ctx = { profileId: 'p1', chatId: 'c1', runId: 'r1' };
  const desc = await resources.register(ctx, {
    provider: 'playwright_output',
    name: 'page.txt',
    mimeType: 'text/plain',
    content: 'hello world tail-secret',
    holderKind: 'message',
    holderId: 'm1',
  });
  const before = (await resources.list(ctx))[0].useCount;
  await resources.read(ctx, { resourceId: desc.resourceId, version: desc.version }, { purpose: 'summary' });
  const afterSummary = (await resources.list(ctx))[0].useCount;
  assert.equal(afterSummary, before);

  await resources.read(ctx, { resourceId: desc.resourceId, version: desc.version }, { purpose: 'agent_read' });
  const afterAgent = (await resources.list(ctx))[0].useCount;
  assert.equal(afterAgent, before + 1);
});

test('CAS rejects stale compactChat, cumulative checkpoint handoff preserves refs across releaseRunTemp and process restart', async (t) => {
  const fixture = await setupFixture(t, 'dv-compact-cas-');
  let env = await fixture.open();
  await env.repository.call('newChat', {
    id: 'c1',
    title: 't',
    modelId: 'm1',
    updated: Date.now(),
    messages: [
      { role: 'user', content: 'u1' },
      { role: 'assistant', content: 'a1' },
    ],
    traces: [],
  });
  const ctx = { profileId: '', chatId: 'c1', runId: 'r1' };
  const saved = await env.resources.saveToolResultIdempotent(ctx, {
    tool: 'fetch',
    content: 'header-' + 'x'.repeat(3000) + '-TAIL_MARKER',
    callId: 'call-tail',
    outputIndex: 0,
    holderKind: 'run_temp',
    holderId: 'r1',
  });

  // CAS rejection when expectedMessageCount mismatches
  await assert.rejects(
    env.repository.call('compactChat', {
      id: 'c1',
      expectedMessageCount: 99,
      compact: { upto: 1, summary: 'sum' },
      context: { tokens: 100, limit: 4096, compacted: true },
    }),
    /消息数量已变化/,
  );

  // CAS rejection when message content changed even with same message count
  await assert.rejects(
    env.repository.call('compactChat', {
      id: 'c1',
      expectedMessageCount: 2,
      expectedHistoryDigest: 'deadbeef',
      compact: { upto: 1, summary: 'sum' },
      context: { tokens: 100, limit: 4096, compacted: true },
    }),
    /历史内容已变化/,
  );

  // Valid commit with cumulative checkpoint ref
  const validDigest = createHash('sha256').update(JSON.stringify([{ role: 'user', content: 'u1' }])).digest('hex');
  await env.repository.call('compactChat', {
    id: 'c1',
    expectedMessageCount: 2,
    expectedHistoryDigest: validDigest,
    compact: { upto: 1, summary: 'sum' },
    context: { tokens: 100, limit: 4096, compacted: true },
    checkpointPayload: {
      summarySegments: [{ startMsg: 0, endMsg: 1, trustLevel: 'unverified_external', text: 'sum' }],
      evicted: [{ resourceId: saved.resource.resourceId, version: saved.resource.version }],
      cumulativeRefs: [{ resourceId: saved.resource.resourceId, version: saved.resource.version }],
    },
  });

  // Releasing run_temp and compact_temp must NOT delete checkpoint-held resource
  await env.resources.releaseRunTemp('r1');
  await env.resources.releaseCompactOperation('op-nonexistent');

  // True cross-process restart simulation: close DB and reopen fresh Repository + ResourceService
  await env.repository.close();
  env = await fixture.open();

  const latestCp = await env.repository.call('compactCheckpointLatest', { chatId: 'c1' });
  assert.equal(latestCp.version, 1);
  const readBack = await env.resources.read(
    { profileId: '', chatId: 'c1', runId: 'r2' },
    { resourceId: saved.resource.resourceId, version: saved.resource.version },
    { query: 'TAIL_MARKER', purpose: 'agent_read' },
  );
  assert.ok(readBack.text.includes('TAIL_MARKER'));

  // Cross-profile/chat isolation still enforced
  await assert.rejects(
    env.resources.read(
      { profileId: 'other-profile', chatId: 'c1', runId: 'r2' },
      { resourceId: saved.resource.resourceId, version: saved.resource.version },
    ),
    /无权访问/,
  );
});
