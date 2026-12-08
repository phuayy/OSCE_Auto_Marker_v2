import test from 'node:test';
import assert from 'node:assert/strict';

import { ERROR_CLAMP_CHARS, errorNeedsToggle } from '../src/lib/sessionCardLayout.js';

test('only a long failure message gets a Show more toggle', () => {
  assert.equal(errorNeedsToggle(''), false);
  assert.equal(errorNeedsToggle(null), false);
  assert.equal(errorNeedsToggle('x'.repeat(ERROR_CLAMP_CHARS)), false);
  assert.equal(errorNeedsToggle('x'.repeat(ERROR_CLAMP_CHARS + 1)), true);
});
