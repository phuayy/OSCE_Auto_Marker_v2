// The communication pass mark, as the rubric editor checks it and as the
// results view reads it back off a sheet.
//
// The server (app/domain/communication_rubric.py) is the gate; the editor
// mirrors its rules so the form can say what is wrong before the round trip,
// and the results view must show the pass mark the scorer actually applied.
// tests/test_communication_pass_mark.py pins the same numbers server-side.
//
// Run with: npm run test:ui
import assert from 'node:assert/strict';
import test from 'node:test';
import * as R from '../src/lib/rubricEditor.js';
import { buildCommunicationCriteria, buildCommunicationSummary } from '../src/lib/resultsModel.js';

const NONE_WORTH_HALF = { All: 4, Most: 3, Some: 2, None: 2 };

function serverRubric(overrides = {}) {
  return {
    schema: 'communication-rubric-v1',
    title: 'Communication',
    scoring_scale: { All: 3, Most: 2, Some: 1, None: 0 },
    pass_threshold: 11,
    criteria: Array.from({ length: 7 }, (_, i) => ({ id: i + 1, section: null, label: `C${i + 1}`, indicators: ['x'] })),
    ...overrides,
  };
}

function withPassMark(overrides, value) {
  return R.setPassThreshold(R.toEditableRubric(serverRubric(overrides)), value);
}

test('a pass mark every student clears is refused, as the server refuses it', () => {
  assert.ok(R.validateEditableRubric(withPassMark({}, 0)).fieldErrors.passThreshold, '0 on 3/2/1/0');
  assert.ok(R.validateEditableRubric(withPassMark({}, '0')).fieldErrors.passThreshold);
  const noneWorthOne = { scoring_scale: { All: 3, Most: 2, Some: 1, None: 1 } };
  assert.ok(
    R.validateEditableRubric(withPassMark(noneWorthOne, 7)).fieldErrors.passThreshold,
    '7 criteria at None worth 1 total at least 7, so 7 passes everyone',
  );
});

test('the lowest pass mark that can fail someone is accepted', () => {
  assert.equal(R.validateEditableRubric(withPassMark({}, 1)).valid, true);
  const noneWorthOne = { scoring_scale: { All: 3, Most: 2, Some: 1, None: 1 } };
  assert.equal(R.validateEditableRubric(withPassMark(noneWorthOne, 8)).valid, true);
});

test('the automatic pass mark sits above the lowest possible total, as the server computes it', () => {
  const editable = R.toEditableRubric(serverRubric({ scoring_scale: NONE_WORTH_HALF, pass_threshold: 21 }));
  assert.equal(editable.passThreshold, null, 'the server default for this scale reads back as automatic');
  const totals = R.deriveRubricTotals(editable);
  assert.equal(totals.passThreshold, 21);
  assert.equal(totals.isAutomatic, true);
  assert.equal(R.deriveRubricTotals(R.toEditableRubric(serverRubric())).passThreshold, 11);
});

const COMMUNICATION_SHEET = {
  scoring_scale: { All: 3, Most: 2, Some: 1, None: 0 },
  criteria: [
    { id: 1, label: 'a', score_label: 'None', points: 0 },
    { id: 2, label: 'b', score_label: 'None', points: 0 },
  ],
};

test('the results view shows the pass mark the sheet applied, 0 included', () => {
  const sheet = {
    ...COMMUNICATION_SHEET,
    scoring_summary: {
      total_score: 0,
      max_score: 6,
      pass_threshold: 0,
      pass_fail: 'Pass',
      decision_reason: 'Pass: total 0/6 meets pass threshold of 0.',
      total_criteria: 2,
      average_score: 0,
    },
  };
  const summary = buildCommunicationSummary(sheet, buildCommunicationCriteria(sheet));
  assert.equal(summary.passThreshold, 0);
  assert.equal(summary.passFail, 'Pass');
});

test('a summary with no pass mark falls back to the rubric rule, not half the maximum', () => {
  const sheet = {
    scoring_scale: NONE_WORTH_HALF,
    criteria: Array.from({ length: 7 }, (_, i) => ({ id: i + 1, label: `C${i}`, score_label: 'None', points: 2 })),
    scoring_summary: { total_score: 14, max_score: 28 },
  };
  const summary = buildCommunicationSummary(sheet, buildCommunicationCriteria(sheet));
  assert.equal(summary.passThreshold, 21);
  assert.equal(summary.passFail, 'Fail', 'a student at the floor fails');
});

test('a criterion\'s label and points are read the way the scorer writes them', () => {
  const [lowercase, missingPoints, blankPoints, zero] = buildCommunicationCriteria({
    criteria: [
      { label: 'x', score_label: 'all', points: 3 },
      { label: 'y', score_label: 'All', points: null },
      { label: 'z', score_label: ' Most ', points: '' },
      { label: 'w', score_label: 'Some', points: 0 },
    ],
  });
  assert.deepEqual([lowercase.scoreLabel, lowercase.points], ['All', 3]);
  assert.deepEqual([missingPoints.scoreLabel, missingPoints.points], ['All', 3]);
  assert.deepEqual([blankPoints.scoreLabel, blankPoints.points], ['Most', 2]);
  assert.deepEqual([zero.scoreLabel, zero.points], ['Some', 0], 'a stored 0 is a score, not a gap');
});
