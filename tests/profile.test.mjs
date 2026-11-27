import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { dataDirectory } from '../dist/desktop/profile.js';

function fixture(t) {
  const root = mkdtempSync(path.join(tmpdir(), 'dv-profile-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  return root;
}

test('profile follows the project after renaming and packaged EXE outside the project', t => {
  const root = fixture(t);
  mkdirSync(path.join(root, 'src/desktop'), { recursive: true });
  writeFileSync(path.join(root, 'src/desktop/main.ts'), '');
  writeFileSync(path.join(root, 'package.json'), '{}');
  assert.equal(dataDirectory(root, '', false), path.join(root, 'data'));
  assert.equal(dataDirectory('', path.join(root, 'release/win-unpacked/DV-AGENT.exe'), true), path.join(root, 'data'));
  const standalone = path.join(root, '../separate-install');
  assert.equal(dataDirectory('', path.join(standalone, 'DV-AGENT.exe'), true), path.join(standalone, 'data'));
});

