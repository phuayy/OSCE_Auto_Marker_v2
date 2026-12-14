import test from 'node:test';
import assert from 'node:assert/strict';

import { browserCanPlayType, playsNatively } from '../src/lib/nativePlayback.js';

const TYPE = 'video/mp4; codecs="hvc1.1.6.L93.B0, mp4a.40.2"';

test('only "probably" counts as playing here', () => {
  assert.equal(playsNatively(TYPE, () => 'probably'), true);
  assert.equal(playsNatively(TYPE, () => 'maybe'), false);
  assert.equal(playsNatively(TYPE, () => ''), false);
});

test('the type is passed through to the capability', () => {
  const asked = [];
  playsNatively(TYPE, (type) => { asked.push(type); return 'probably'; });
  assert.deepEqual(asked, [TYPE]);
});

test('an absent type is never asked about', () => {
  let calls = 0;
  const canPlayType = () => { calls += 1; return 'probably'; };
  assert.equal(playsNatively(null, canPlayType), false);
  assert.equal(playsNatively(undefined, canPlayType), false);
  assert.equal(playsNatively('', canPlayType), false);
  assert.equal(calls, 0);
});

test('a capability that throws means no', () => {
  assert.equal(playsNatively(TYPE, () => { throw new Error('boom'); }), false);
});

test('the default adapter answers no where there is no document', () => {
  assert.equal(browserCanPlayType(TYPE), '');
  assert.equal(playsNatively(TYPE), false);
});
