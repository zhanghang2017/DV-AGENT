import test from 'node:test';
import assert from 'node:assert/strict';
import { identifyImage } from '../dist/desktop/image-upload.js';
import { BrowserTools, browserTools } from '../dist/desktop/browser-tools.js';

const png = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=',
  'base64',
);

test('legacy image upload tools are removed from model-visible browserTools', () => {
  assert.ok(!browserTools.find((tool) => tool.function.name === 'browser_prepare_image'));
  assert.ok(!browserTools.find((tool) => tool.function.name === 'browser_upload_image'));
});

test('browser_prepare_image is rejected by BrowserTools', async () => {
  const tab = { id: 't', revision: 1, view: { webContents: { getURL: () => 'https://ordinary.test/page' } } };
  const tools = new BrowserTools({ get: () => tab, select() {} });
  await assert.rejects(
    tools.run('browser_prepare_image', { source: { type: 'file', path: 'x.png' } }, { tabId: 't' }, async () => {}, new AbortController().signal),
    /未知浏览器工具/,
  );
});

test('identifyImage supports PNG, JPEG, GIF, WebP, SVG and rejects HTML pretending to be PNG', () => {
  for (const [bytes, mime] of [
    [png, 'image/png'],
    [Buffer.from([255, 216, 255, 1]), 'image/jpeg'],
    [Buffer.from('GIF89a'), 'image/gif'],
    [Buffer.from('RIFF1234WEBP'), 'image/webp'],
    [Buffer.from('<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>'), 'image/svg+xml'],
  ]) {
    assert.equal(identifyImage(bytes).mimeType, mime);
  }
  assert.throws(() => identifyImage(Buffer.from('<html>login</html>')), /不是支持/);
  assert.equal(identifyImage(Buffer.from('<?xml version="1.0"?>\n<!-- exported -->\n<svg></svg>')).mimeType, 'image/svg+xml');
  assert.equal(identifyImage(Buffer.from('<svg/>')).mimeType, 'image/svg+xml');
});
