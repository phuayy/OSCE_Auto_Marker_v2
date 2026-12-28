// A score sheet's `warnings` reach the examiner, in plain words.
//
// Run with: node --test test/sheetWarnings.test.mjs
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

import { panelCsvRows, panelReport } from '../src/lib/panelReport.js';

const alias = { '@': fileURLToPath(new URL('../src', import.meta.url)) };
const load = async (path) =>
  (await runnerImport(fileURLToPath(new URL(path, import.meta.url)), { configFile: false, logLevel: 'silent', resolve: { alias } })).module;
const describe = async (...args) => (await import('../src/lib/sheetWarnings.js')).describeSheetWarnings(...args);
const text = (html) => html.replaceAll('&quot;', '"').replaceAll('&#x27;', "'");

const LABELS = ['Greets', 'Asks about allergies', 'Asks about duration', 'Explains the plan'];
const criteria = LABELS.map((label, index) => ({ id: index + 1, label, value: 'Yes' }));

test('an unanswered criterion is named, with the mark that stands in for it', async () => {
  const warnings = [
    'Criteria count must match extracted rubric criteria exactly. Expected 4, got 3.',
    "Criterion 4 ('Explains the plan') has no answer.",
    'criteria[2] value must be exactly Yes or No.',
  ];
  assert.deepEqual(await describe({ criteria, warnings }), [
    'The AI did not give exactly one answer for each criterion.',
    'The AI gave no usable answer for criteria 2 ("Asks about allergies") and 4 ("Explains the plan"), so they were recorded as No.',
  ]);
});

test('a communication criterion is found by its rubric id, or by its position', async () => {
  const sheet = {
    criteria: [{ id: 3, label: 'Listens' }, { id: 7, label: 'Closes' }],
    warnings: [
      "Criterion 7 ('Closes (well)') was answered 2 times; answer it exactly once.",
      'criteria[1].timestamp 01:15:00 is after the end of the recording (00:00:30); cite the moment in the transcript where the evidence occurs.',
      'criteria[2].evidence must contain a sentence.',
    ],
  };
  assert.deepEqual(await describe(sheet, { placeholder: 'None' }), [
    'The AI gave no usable answer for criterion 7 ("Closes"), so it was recorded as None.',
    'The AI\'s evidence time for criterion 3 ("Listens") was after the end of the recording, so it was removed.',
    'The AI gave no reason for its mark on criterion 7 ("Closes").',
  ]);
});

test('every warning the scorers write today has a plain sentence', async () => {
  const warnings = [
    "criteria item 2 has id 9, which is not a rubric criterion id.",
    'criteria[1] missing reason.',
    'criteria[1] missing or invalid timestamp (expected HH:MM:SS).',
    'criteria[1] timestamp 01:15:00 is after the end of the recording (00:00:30); cite the moment.',
    "criteria[1].score_label must be one of ['All', 'Most', 'Some', 'None'].",
    'criteria[1].timestamp must be a valid HH:MM:SS string.',
    'keep_start_stop.keep must contain at least one sentence.',
    'keep_start_stop.stop must be coaching feedback for the student, not transcript quotes or speaker-tag snippets.',
    "Field 'keep_start_stop' must be an object.",
    "Field 'overall_summary' must be a non-empty string.",
    'Repair attempt 1 failed: Error code: 429 - {"error": "rate"}',
  ];
  for (const warning of warnings) {
    const [note] = await describe({ criteria, warnings: [warning] });
    assert.doesNotMatch(note, /criteria\[|keep_start_stop|Field '|HH:MM|must |score_label|429/, warning);
  }
});

test('a warning with no sentence of its own is shown as it stands, once', async () => {
  const cut = 'The case study prints a cut score of 6 of 8; this result uses 4 of 8 (at least half of the criteria).';
  assert.deepEqual(await describe({ criteria, warnings: [cut, 'Something new.', cut] }), [cut, 'Something new.']);
});

test('a sheet without warnings, or with something else there, says nothing', async () => {
  for (const sheet of [null, {}, { criteria }, { criteria, warnings: [] }, { criteria, warnings: 'x' }, { warnings: [null, ' '] }]) {
    assert.deepEqual(await describe(sheet), []);
  }
});

test('the communication tab shows the notes, and nothing without them', async () => {
  const { default: Tab } = await load('../src/workspace/CommunicationScoresTab.jsx');
  const html = (props) => text(renderToStaticMarkup(createElement(Tab, { criteria: [], summary: null, ...props })));
  const shown = html({ warnings: ['The AI gave no usable answer for criterion 4, so it was recorded as None.'] });
  assert.match(shown, /role="note"[^>]*>.*Check these marks.*recorded as None/);
  assert.doesNotMatch(html({}), /Check these marks/);
});

const vote = (index, votes, resolution) => ({ index, votes, reasons: [], timestamps: [], resolution });
const marker = (key, warnings) => ({ key, provider_id: key, model: 'm', warnings });
const UNANSWERED = "Criterion 4 ('Explains the plan'): no usable Yes/No from a, so it was decided without that vote.";
const CUT = 'The case study prints a cut score of 3 of 4; this result uses 2 of 4 (at least half of the criteria).';
const RECONCILED = {
  criteria,
  warnings: [CUT, UNANSWERED],
  panel: {
    markers: [
      marker('a', [CUT, "Criterion 4 ('Explains the plan') has no answer.", 'criteria[2] missing reason.']),
      marker('b', [CUT]),
    ],
    criteria: [vote(3, ['No answer', 'Yes'], 'sole_marker')],
    warnings: [CUT, UNANSWERED],
  },
};

test("a panel adds each marker's own warnings, never one its notes already give", () => {
  assert.deepEqual(panelReport(RECONCILED).markerNotes, [
    'Marker A: The AI gave no reason for its mark on criterion 2 ("Asks about allergies").',
  ]);
});

test('a sheet that is one marker’s own needs no letter and repeats nothing', () => {
  const own = [CUT, "Criterion 4 ('Explains the plan') has no answer.", 'criteria[2] missing reason.'];
  const report = panelReport({
    criteria,
    warnings: own,
    panel: {
      markers: [marker('a', own)],
      criteria: [],
      degraded: { reason: 'Marker b failed', marker: 'a' },
      warnings: ["Criterion 4 ('Explains the plan'): marker a gave no usable Yes/No; the No on the sheet is a placeholder."],
    },
  });
  assert.deepEqual(report.markerNotes, [CUT, 'The AI gave no reason for its mark on criterion 2 ("Asks about allergies").']);
});

test('a panel sheet from before those notes still says a marker did not answer', () => {
  const report = panelReport({
    criteria,
    panel: { markers: [marker('a', ['criteria[4] value must be exactly Yes or No.']), marker('b')], criteria: [], warnings: [] },
  });
  assert.deepEqual(report.markerNotes, [
    'Marker A: The AI gave no usable answer for criterion 4 ("Explains the plan"), so it was recorded as No.',
  ]);
});

test('the panel summary shows its notes in one box, each once', async () => {
  const { PanelMarkingSummary } = await load('../src/PanelMarkingSummary.jsx');
  const html = (sheet) => text(renderToStaticMarkup(createElement(PanelMarkingSummary, { report: panelReport(sheet) })));
  const shown = html(RECONCILED);
  assert.equal(shown.split('role="note"').length - 1, 1);
  for (const note of [CUT, UNANSWERED, 'Marker A: The AI gave no reason']) {
    assert.equal(shown.split(note).length - 1, 1, note);
  }
  assert.doesNotMatch(html({ criteria, panel: { markers: [marker('a')], criteria: [], warnings: [] } }), /role="note"/);
  assert.equal(panelCsvRows(panelReport(RECONCILED)).filter(([name]) => name === 'Note').length, 3);
});

test('the workspace hands both sheets to those notes, and a panel sheet only to the panel', () => {
  const source = readFileSync(new URL('../src/workspace/SessionWorkspace.jsx', import.meta.url), 'utf8');
  assert.match(source, /contentPanel \? null : <SheetWarningsNote notes=\{describeSheetWarnings\(scoreReport\)\}/);
  assert.match(source, /warnings=\{describeSheetWarnings\(communicationPayload, \{ placeholder: 'None' \}\)\}/);
});
