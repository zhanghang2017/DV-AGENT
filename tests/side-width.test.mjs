import test from 'node:test';
import assert from 'node:assert/strict';
import {
  DEFAULT_SIDE_WIDTH,
  MIN_SIDE_WIDTH,
  MAX_SIDE_WIDTH,
  MIN_WORKSPACE_WIDTH,
  SASH_WIDTH,
  clampSideWidth
} from '../dist/desktop/tabs.js';

test('clampSideWidth enforces default, min, max, and window workspace bounds with sash', () => {
  assert.equal(DEFAULT_SIDE_WIDTH, 480);
  assert.equal(SASH_WIDTH, 3);
  assert.equal(clampSideWidth(Number.NaN, 1440), DEFAULT_SIDE_WIDTH);
  assert.equal(clampSideWidth(200, 1440), MIN_SIDE_WIDTH);
  assert.equal(clampSideWidth(620.4, 1440), 620);
  assert.equal(clampSideWidth(1200, 1440), MAX_SIDE_WIDTH);
  assert.equal(clampSideWidth(800, 980), 980 - MIN_WORKSPACE_WIDTH - SASH_WIDTH);
  assert.equal(clampSideWidth(500, 500), MIN_SIDE_WIDTH);
});
