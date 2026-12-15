// Unit tests for the case-study swap's eligibility rule and wording.
//
// Run with: node --test test/*.test.mjs
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  buildCaseStudyForm,
  caseStudyEndpoint,
  caseStudySwapAvailability,
  describeCaseStudySwapped,
} from '../src/lib/caseStudySwap.js';

const fresh = { id: 's1', status: 'uploaded', outputs: {} };

test('a session nobody has marked yet may swap its case study', () => {
  for (const status of ['uploaded', 'cropped', 'failed', 'cancelled', 'completed']) {
    assert.deepEqual(caseStudySwapAvailability({ ...fresh, status }), { allowed: true, reason: null }, status);
  }
});

test('a clip child points back at its recording', () => {
  const result = caseStudySwapAvailability({ ...fresh, parentSessionId: 'p' });
  assert.equal(result.allowed, false);
  assert.match(result.reason, /recording it was cut from/);
});

test('a session in flight cannot', () => {
  for (const status of ['assembling', 'queued', 'processing']) {
    const result = caseStudySwapAvailability({ ...fresh, status });
    assert.equal(result.allowed, false, status);
    assert.match(result.reason, /being processed/);
  }
});

test('a session that already has marks cannot', () => {
  const result = caseStudySwapAvailability({ ...fresh, status: 'completed', outputs: { scores: { fileName: 'x.json' } } });
  assert.equal(result.allowed, false);
  assert.match(result.reason, /already been marked/);
});

test('the clip-child rule is judged before the others, as the server does', () => {
  const result = caseStudySwapAvailability({ ...fresh, parentSessionId: 'p', status: 'processing' });
  assert.match(result.reason, /recording it was cut from/);
});

test('the form carries the file under the field the route reads', () => {
  const file = new File(['%PDF'], 'case.pdf', { type: 'application/pdf' });
  const form = buildCaseStudyForm(file);
  assert.ok(form instanceof FormData);
  assert.equal(form.get('caseStudy').name, 'case.pdf');
});

test('the endpoint encodes the id', () => {
  assert.equal(caseStudyEndpoint('a b'), '/api/sessions/a%20b/case-study');
});

test('the confirmation says who uses the new case study next', () => {
  assert.match(describeCaseStudySwapped({ workflow: 'long' }), /clips assessed from now on/i);
  assert.match(describeCaseStudySwapped({ outputs: { videoClips: [{ id: 'a' }] } }), /clips assessed from now on/i);
  assert.match(describeCaseStudySwapped({ workflow: 'standard' }), /next run/);
});
