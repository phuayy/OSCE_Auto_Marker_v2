// Unit tests for the per-session communication rubric choice.
//
// Run with: node --test test/*.test.mjs
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  communicationRubricChangeAvailability,
  communicationRubricEndpoint,
  defaultVersionId,
  describeCommunicationRubricChanged,
  describeSessionRubric,
  versionOptionLabel,
} from '../src/lib/communicationRubricChoice.js';

const fresh = { id: 's1', status: 'uploaded', outputs: {} };

test('the endpoint encodes the id', () => {
  assert.equal(communicationRubricEndpoint('a b'), '/api/sessions/a%20b/communication-rubric');
});

test('the default is the active version, else the highest number, else null', () => {
  const versions = [
    { id: 'v3', versionNumber: 3, status: 'retired' },
    { id: 'v2', versionNumber: 2, status: 'active' },
  ];
  assert.equal(defaultVersionId(versions), 'v2');
  assert.equal(defaultVersionId(versions.map((v) => ({ ...v, status: 'retired' }))), 'v3');
  assert.equal(defaultVersionId([]), null);
  assert.equal(defaultVersionId(undefined), null);
});

test('an option names the version, its title and whether it is the latest', () => {
  assert.equal(
    versionOptionLabel({ versionNumber: 3, title: 'OSCE rubric', status: 'active' }),
    'Version 3 · OSCE rubric (latest)',
  );
  assert.equal(versionOptionLabel({ versionNumber: 2, title: 'Old', status: 'retired' }), 'Version 2 · Old');
  assert.equal(versionOptionLabel({ versionNumber: 1, status: 'retired' }), 'Version 1');
});

test('a session nobody has marked yet may change its rubric', () => {
  for (const status of ['uploaded', 'cropped', 'failed', 'cancelled', 'completed']) {
    assert.deepEqual(communicationRubricChangeAvailability({ ...fresh, status }), { allowed: true, reason: null }, status);
  }
});

test('refusals mirror the server, in its order', () => {
  const child = communicationRubricChangeAvailability({ ...fresh, parentSessionId: 'p', status: 'processing' });
  assert.equal(child.reason, 'Change the communication rubric on the recording it was cut from.');
  const busy = communicationRubricChangeAvailability({ ...fresh, status: 'queued' });
  assert.equal(busy.reason, 'This session is being processed; wait for it to finish.');
  const marked = communicationRubricChangeAvailability({
    ...fresh,
    status: 'completed',
    outputs: { communicationScores: { fileName: 'x.json' } },
  });
  assert.equal(marked.allowed, false);
  assert.equal(
    marked.reason,
    'This session has already been marked; its communication marks were made against the current rubric.',
  );
});

test('content marks alone do not block a rubric change', () => {
  assert.equal(
    communicationRubricChangeAvailability({ ...fresh, outputs: { scores: { fileName: 'x.json' } } }).allowed,
    true,
  );
});

test('the session shows its version, or the latest for a legacy session', () => {
  assert.equal(describeSessionRubric({ communicationRubric: { versionId: 'v', versionNumber: 4 } }), 'Version 4');
  assert.equal(describeSessionRubric({ communicationRubric: null }), 'Latest version');
  assert.equal(describeSessionRubric({}), 'Latest version');
});

test('the confirmation says who uses the chosen rubric next', () => {
  assert.match(describeCommunicationRubricChanged({ workflow: 'long' }), /clips assessed from now on/i);
  assert.match(describeCommunicationRubricChanged({ outputs: { videoClips: [{ id: 'a' }] } }), /clips assessed from now on/i);
  assert.match(describeCommunicationRubricChanged({ workflow: 'standard' }), /next run/);
});
