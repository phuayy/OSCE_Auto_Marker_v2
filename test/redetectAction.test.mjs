// Unit tests for the Re-detect action's availability, request and wording.
//
// Run with: node --test test/*.test.mjs
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  REDETECT_QUEUED_NOTICE,
  redetectAvailability,
  redetectEndpoint,
} from '../src/lib/redetectAction.js';

test('the endpoint encodes the id', () => {
  assert.equal(redetectEndpoint('a b'), '/api/sessions/a%20b/redetect');
});

test('an owner may re-detect unless a clip export is cutting', () => {
  assert.deepEqual(redetectAvailability({ mayMutate: true, exportRunning: false }), { allowed: true, reason: null });
  const running = redetectAvailability({ mayMutate: true, exportRunning: true });
  assert.equal(running.allowed, false);
  assert.match(running.reason, /export/i);
});

test('someone else’s recording is not theirs to re-detect', () => {
  const result = redetectAvailability({ mayMutate: false, exportRunning: false });
  assert.equal(result.allowed, false);
  assert.match(result.reason, /creator|admin/i);
});

test('the notice says what is kept', () => {
  assert.match(REDETECT_QUEUED_NOTICE, /exported clips/i);
});
