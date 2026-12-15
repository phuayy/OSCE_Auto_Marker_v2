import assert from 'node:assert/strict';
import { test } from 'node:test';

import { MAX_REASONS_SHOWN, describeStitch } from '../src/lib/stitchSummary.js';

const parts = [
  { originalName: 'a.mp4', sizeBytes: 1, durationSeconds: 65, offsetSeconds: 0 },
  { originalName: 'b.mp4', sizeBytes: 1, durationSeconds: 3600, offsetSeconds: 65 },
  { originalName: 'c.mp4', sizeBytes: 1, durationSeconds: 5, offsetSeconds: 3665 },
];

test('a session that was not joined has no summary', () => {
  assert.equal(describeStitch(null), null);
  assert.equal(describeStitch(undefined), null);
  assert.equal(describeStitch('copy'), null);
});

test('a copy join says so and lists where each part starts', () => {
  const summary = describeStitch({ method: 'copy', reasons: [], parts });
  assert.equal(summary.headline, 'Joined from 3 recordings without re-encoding.');
  assert.deepEqual(summary.detail, []);
  assert.deepEqual(summary.parts, [
    { name: 'a.mp4', startsAt: '0:00' },
    { name: 'b.mp4', startsAt: '1:05' },
    { name: 'c.mp4', startsAt: '1:01:05' },
  ]);
});

test('a re-encode carries the server reasons verbatim, capped', () => {
  const reasons = Array.from({ length: MAX_REASONS_SHOWN + 3 }, (_, i) => `Part ${i + 1} differs.`);
  const summary = describeStitch({ method: 'reencode', reasons, parts });
  assert.equal(summary.headline, 'Joined from 3 recordings by re-encoding them to one format.');
  assert.equal(summary.detail.length, MAX_REASONS_SHOWN);
  assert.equal(summary.detail[0], 'Part 1 differs.');
});

test('a malformed record degrades instead of throwing', () => {
  assert.equal(describeStitch({ method: 'teleport', parts }), null);
  assert.equal(describeStitch({ method: 'constructor' }), null);
  const bare = describeStitch({ method: 'copy' });
  assert.equal(bare.headline, 'Joined from several recordings without re-encoding.');
  assert.deepEqual(bare.parts, []);
  assert.deepEqual(bare.detail, []);
  const odd = describeStitch({ method: 'reencode', reasons: [null, '  ', 'x'], parts: [{}, null] });
  assert.deepEqual(odd.detail, ['x']);
  assert.deepEqual(odd.parts, [
    { name: 'Recording 1', startsAt: '0:00' },
    { name: 'Recording 2', startsAt: '0:00' },
  ]);
  assert.equal(odd.headline, 'Joined from 2 recordings by re-encoding them to one format.');
});

test('one recording reads in the singular', () => {
  assert.equal(
    describeStitch({ method: 'copy', parts: [parts[0]] }).headline,
    'Joined from 1 recording without re-encoding.',
  );
});
