// An evidence timestamp names one second, whoever reads it. This is the
// browser half; fastapi_backend/tests/test_evidence_timestamps.py reads the
// same fixture, so the second the player seeks to is the second the scorer
// wrote and the panel adjudicator read.
//
// Run with: npm run test:ui
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { parseEvidenceTimestamp } from '../src/lib/format.js';
import { buildCommunicationCriteria, buildContentCriteria } from '../src/lib/resultsModel.js';

const CASES = JSON.parse(
  readFileSync(new URL('./fixtures/evidence_timestamps.json', import.meta.url), 'utf8'),
);

for (const c of CASES) {
  test(`${JSON.stringify(c.input)} names ${c.seconds} (${c.why})`, () => {
    assert.equal(parseEvidenceTimestamp(c.input), c.seconds);
  });
}

test('a three-digit-minute citation seeks to that minute in both score tabs', () => {
  const [content] = buildContentCriteria({ criteria: [{ label: 'Asks', value: 'Yes', timestamp: '120:05' }] });
  assert.equal(content.timestampSeconds, 7205);
  const [communication] = buildCommunicationCriteria({ criteria: [{ label: 'Rapport', timestamp: '120:05' }] });
  assert.equal(communication.timestampSeconds, 7205);
});
