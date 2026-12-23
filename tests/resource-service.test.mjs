import assert from 'node:assert/strict';
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { ResourceService } from '../dist/desktop/resource-service.js';
import { normalizePlaywrightMcpOutput } from '../dist/desktop/browser-mcp-host.js';
import { ToolResults } from '../dist/desktop/tool-results.js';
import { ArtifactsStore } from '../dist/desktop/artifacts.js';

test('ResourceService registers immutable versions, isolates scopes, and imports Playwright outputs', async () => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'dv-res-'));
  try {
    const toolResults = new ToolResults(path.join(dir, 'tool-results'));
    const artifacts = new ArtifactsStore(path.join(dir, 'artifacts'));
    const resources = new ResourceService(path.join(dir, 'blobs'), undefined, { toolResults, artifacts });

    const ctxA = { profileId: 'p1', chatId: 'c1', runId: 'r1' };
    const ctxOtherProfile = { profileId: 'p2', chatId: 'c1', runId: 'r2' };
    const ctxSibling = { profileId: 'p1', chatId: 'c1', runId: 'r1:worker:w2', parentRunId: 'r1' };
    const ctxChild = { profileId: 'p1', chatId: 'c1', runId: 'r1:worker:w1', parentRunId: 'r1' };

    // 1. Overwrite creates immutable v1 and v2; old ref still reads v1
    const v1 = await resources.register(ctxA, {
      provider: 'workspace',
      sourceKey: 'data.json',
      name: 'data.json',
      mimeType: 'application/json',
      content: '{"v":1}',
      callId: 'call-1',
    });
    const v2 = await resources.register(ctxA, {
      provider: 'workspace',
      sourceKey: 'data.json',
      name: 'data.json',
      mimeType: 'application/json',
      content: '{"v":2}',
      callId: 'call-2',
    });
    assert.equal(v1.resourceId, v2.resourceId);
    assert.equal(v1.version, 1);
    assert.equal(v2.version, 2);

    const read1 = await resources.read(ctxA, { resourceId: v1.resourceId, version: 1 });
    const read2 = await resources.read(ctxA, { resourceId: v2.resourceId, version: 2 });
    assert.equal(read1.text, '{"v":1}');
    assert.equal(read2.text, '{"v":2}');

    // 2. Idempotent registration by (callId, outputIndex)
    const v2Dup = await resources.register(ctxA, {
      provider: 'workspace',
      sourceKey: 'data.json',
      name: 'data.json',
      mimeType: 'application/json',
      content: '{"v":999}',
      callId: 'call-2',
      outputIndex: 0,
    });
    assert.equal(v2Dup.version, 2);

    // 3. Cross-profile and sibling-subagent isolation
    await assert.rejects(() => resources.read(ctxOtherProfile, { resourceId: v1.resourceId, version: 1 }));
    const childRes = await resources.register(ctxChild, {
      provider: 'tool_result',
      name: 'child-secret.txt',
      mimeType: 'text/plain',
      content: 'secret-from-w1',
    });
    await assert.rejects(() => resources.read(ctxSibling, { resourceId: childRes.resourceId, version: 1 }));

    // 4. Playwright output normalization & import
    const norm = normalizePlaywrightMcpOutput(
      'browser_evaluate',
      [{ type: 'text', text: '### Result\n- [Evaluation result](data\\playwright-mcp-output\\r1\\links.json)\n### Ran Playwright code\n```js\n1+1\n```' }],
      undefined,
    );
    assert.ok(!norm.content[0].text.includes('Ran Playwright code'));
    assert.deepEqual(norm.playwrightOutputs, ['data\\playwright-mcp-output\\r1\\links.json']);
    assert.ok(norm.contentHash);

    const pwDir = path.join(dir, 'pw-out');
    await mkdir(path.join(pwDir, 'r1'), { recursive: true });
    await writeFile(path.join(pwDir, 'r1', 'links.json'), JSON.stringify({ items: [1, 2, 3] }), 'utf8');
    const imported = await resources.importPlaywrightOutput(ctxA, pwDir, 'r1', 'data\\playwright-mcp-output\\r1\\links.json', 'call-pw');
    const readPw = await resources.read(ctxA, { resourceId: imported.resourceId, version: 1 }, { query: 'items' });
    assert.ok(readPw.text.includes('items'));

    // 5. External MCP pending resource_link -> resolvePending & disconnect/revocation semantics
    let connected = true;
    let allowed = true;
    resources.registerProvider({
      id: 'external_mcp',
      resolvePending: async (_ctx, desc) => {
        if (!connected) throw new Error('disconnected');
        return { content: `fetched:${desc.origin.uri}`, mimeType: 'text/plain' };
      },
    });
    const linkDesc = await resources.register(
      { ...ctxA, isAccountAllowed: () => allowed },
      {
        provider: 'external_mcp',
        sourceKey: 'mcp:srvA:acc1:mcp://doc/1',
        name: 'doc1',
        status: 'pending',
        hostSaved: false,
        origin: { provider: 'external_mcp', server: 'srvA', account: 'acc1', uri: 'mcp://doc/1' },
      },
    );
    const resolvedLink = await resources.read({ ...ctxA, isAccountAllowed: () => allowed }, { resourceId: linkDesc.resourceId });
    assert.equal(resolvedLink.text, 'fetched:mcp://doc/1');

    // Already saved version remains readable even when disconnected
    connected = false;
    const cachedRead = await resources.read(ctxA, { resourceId: linkDesc.resourceId, version: resolvedLink.ref.version });
    assert.equal(cachedRead.text, 'fetched:mcp://doc/1');

    // Pending un-fetched link with revoked account is blocked
    const pending2 = await resources.register(ctxA, {
      provider: 'external_mcp',
      sourceKey: 'mcp:srvA:acc1:mcp://doc/2',
      name: 'doc2',
      status: 'pending',
      hostSaved: false,
      origin: { provider: 'external_mcp', server: 'srvA', account: 'acc1', uri: 'mcp://doc/2' },
    });
    allowed = false;
    await assert.rejects(() => resources.read({ ...ctxA, isAccountAllowed: () => allowed }, { resourceId: pending2.resourceId }));
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
