// Unit tests for reading a panel-marked sheet's `panel` block.
//
// Run with: npm run test:ui  (node --test, no test framework dependency)
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

import {
  describeAgreement,
  describeResolution,
  markerInitial,
  markerLabel,
  panelCsvColumns,
  panelCsvRows,
  panelReport,
} from '../src/lib/panelReport.js';

const PANEL_SHEET = {
  criteria: [{ label: 'a' }, { label: 'b' }, { label: 'c' }],
  panel: {
    schema: 'content-panel-v1',
    markers: [
      { key: 'nvidia__nemotron', provider_id: 'nvidia', model: 'nemotron', summary: { pass_fail: 'Pass', yes_count: 3 } },
      { key: 'gemini__pro', provider_id: 'gemini', model: 'pro', summary: { pass_fail: 'Fail', yes_count: 2 } },
    ],
    adjudicator: { provider_id: 'deepseek', model: 'chat', called: true, ok: true, feedback_source: 'merged' },
    agreement: { total: 3, agreed: 2, disputed: 1, percent: 0.6667, cohen_kappa: 0.4, pass_fail_agreed: false },
    criteria: [
      { index: 0, votes: ['Yes', 'Yes'], reasons: ['r1', 'r2'], timestamps: ['00:00:01', '00:00:02'], resolution: 'agreed' },
      { index: 1, votes: ['Yes', 'No'], reasons: ['r1', 'r2'], timestamps: ['00:00:01', '00:00:00'], resolution: 'adjudicated', sided_with: 1, confidence: 0.8, reason: 'judged' },
      { index: 2, votes: ['No', 'Yes'], reasons: ['r1', 'r2'], timestamps: ['', ''], resolution: 'tie_break:lenient' },
    ],
    tie_break: 'lenient',
    degraded: null,
    warnings: ['one note'],
  },
};

test('a sheet without a panel block yields no report', () => {
  assert.equal(panelReport(null), null);
  assert.equal(panelReport({ criteria: [] }), null);
  assert.equal(panelReport({ panel: 'nope' }), null);
});

test('markers, adjudicator and agreement are read for display', () => {
  const report = panelReport(PANEL_SHEET);
  assert.deepEqual(
    report.markers.map((marker) => [marker.initial, marker.label, marker.passFail, marker.yesCount]),
    [['A', 'nvidia:nemotron', 'Pass', 3], ['B', 'gemini:pro', 'Fail', 2]],
  );
  assert.deepEqual(report.adjudicator, { label: 'deepseek:chat', called: true, ok: true, feedbackSource: 'merged' });
  assert.equal(report.agreementLabel, '2/3 agreed · κ 0.40 · markers split on pass/fail');
  assert.equal(report.tieBreak, 'lenient');
  assert.equal(report.degraded, null);
  assert.deepEqual(report.warnings, ['one note']);
  assert.equal(report.disputedCount, 2);
});

test('each criterion is joined by index with its votes and resolution', () => {
  const report = panelReport(PANEL_SHEET);
  const agreed = report.criteria.get(0);
  assert.equal(agreed.disputed, false);
  assert.equal(agreed.label, 'Markers agreed');
  assert.deepEqual(agreed.votes, ['Yes', 'Yes']);

  const adjudicated = report.criteria.get(1);
  assert.equal(adjudicated.disputed, true);
  assert.equal(adjudicated.label, 'Adjudicated');
  assert.equal(adjudicated.tone, 'attention');
  assert.equal(adjudicated.sidedWith, 1);
  assert.equal(adjudicated.confidence, 0.8);
  assert.equal(adjudicated.reason, 'judged');

  const tieBroken = report.criteria.get(2);
  assert.equal(tieBroken.label, 'Tie-break (lenient)');
  assert.equal(tieBroken.tone, 'warning');
  assert.equal(tieBroken.sidedWith, null);
  assert.equal(report.criteria.get(7), undefined);
});

test('a dispute a majority of markers settled is counted apart from the tie-breaks', () => {
  const report = panelReport({
    panel: {
      markers: [{ key: 'a' }, { key: 'b' }, { key: 'c' }],
      adjudicator: { called: false },
      criteria: [
        { index: 0, votes: ['Yes', 'No', 'No'], resolution: 'majority', sided_with: 1 },
        { index: 1, votes: ['Yes', 'Yes', 'Yes'], resolution: 'agreed' },
      ],
      tie_break: 'lenient',
    },
  });
  const settled = report.criteria.get(0);
  assert.equal(settled.disputed, true);
  assert.equal(settled.label, 'Majority of markers');
  assert.equal(report.disputedCount, 1);
  assert.equal(report.majorityCount, 1);
  assert.equal(panelReport(PANEL_SHEET).majorityCount, 0);
});

test('a degraded panel is surfaced with its reason', () => {
  const report = panelReport({
    panel: {
      markers: [{ key: 'gemini__pro', provider_id: 'gemini', model: 'pro' }],
      adjudicator: { called: false },
      agreement: null,
      criteria: [{ index: 0, votes: ['Yes'], resolution: 'sole_marker' }],
      degraded: { reason: 'nvidia died', effective_mode: 'single', marker: 'gemini__pro' },
      warnings: ['Marker nvidia__nemotron failed and was left out: boom'],
    },
  });
  assert.deepEqual(report.degraded, { reason: 'nvidia died', marker: 'gemini__pro' });
  assert.equal(report.agreementLabel, '');
  assert.equal(report.criteria.get(0).label, 'Single marker');
  assert.equal(report.criteria.get(0).disputed, false);
  assert.equal(report.disputedCount, 0);
});

test('labels and helpers', () => {
  assert.equal(markerLabel({ provider_id: 'openai', model: 'gpt' }), 'openai:gpt');
  assert.equal(markerLabel({ providerId: 'openai' }), 'openai');
  assert.equal(markerLabel({ key: 'k' }), 'k');
  assert.equal(markerLabel(null), '');
  assert.equal(markerInitial(0), 'A');
  assert.equal(markerInitial(2), 'C');
  assert.deepEqual(describeResolution('agreed'), { label: 'Markers agreed', tone: 'neutral' });
  assert.deepEqual(describeResolution('tie_break:first_marker'), { label: 'Tie-break (first marker)', tone: 'warning' });
  assert.deepEqual(describeResolution('majority'), { label: 'Majority of markers', tone: 'warning' });
  assert.deepEqual(describeResolution(''), { label: 'Unknown', tone: 'neutral' });
  assert.equal(describeAgreement({ total: 25, agreed: 22 }), '22/25 agreed');
  assert.equal(describeAgreement({ total: 25, agreed: 22, cohen_kappa: null }), '22/25 agreed');
  assert.equal(describeAgreement(null), '');
});

test('the CSV gains a votes column and a decided-by column', () => {
  const report = panelReport(PANEL_SHEET);
  assert.deepEqual(panelCsvColumns(report, 1), ['A: Yes / B: No', 'Adjudicated']);
  assert.deepEqual(panelCsvColumns(report, 9), ['', '']);
  assert.deepEqual(panelCsvColumns(null, 1), []);
});

test('a marker that gave no usable answer is shown as such, not as a No', () => {
  const report = panelReport({
    panel: {
      markers: [{ key: 'a' }, { key: 'b' }],
      criteria: [
        { index: 0, votes: ['No answer', 'Yes'], resolution: 'sole_marker' },
        { index: 1, votes: ['No answer', 'No answer'], resolution: 'unanswered' },
      ],
    },
  });
  assert.equal(report.disputedCount, 0);
  assert.deepEqual(panelCsvColumns(report, 0), ['A: No answer / B: Yes', 'Single marker']);
  assert.deepEqual(panelCsvColumns(report, 1), ['A: No answer / B: No answer', 'No marker answered']);
  assert.equal(report.criteria.get(1).tone, 'warning');
});

// One marker's own sheet, shown because criterion 2 was left blank by all and
// would have decided the verdict; marker c had died before that.
const DEAD = 'Marker nvidia__c failed and was left out: exit code 1';
const NO_KEY = 'Marker openai:d has no API key configured here and was dropped.';
function degradedSheet(reason) {
  return {
    panel: {
      markers: [{ key: 'nvidia__a', provider_id: 'nvidia', model: 'a' }],
      adjudicator: { provider_id: 'nvidia', model: 'adj', called: true },
      criteria: [
        { index: 0, votes: ['Yes'], resolution: 'sole_marker' },
        { index: 1, votes: ['No answer'], resolution: 'unanswered' },
      ],
      degraded: { reason, marker: 'nvidia__a' },
      warnings: [DEAD, NO_KEY],
    },
  };
}

test('a dead or dropped marker is reported unless the degraded reason already says it', () => {
  assert.deepEqual(panelReport(degradedSheet('A blank would decide.')).warnings, [DEAD, NO_KEY]);
  assert.deepEqual(panelReport(degradedSheet(`Only one marker produced a sheet. ${DEAD}`)).warnings, [NO_KEY]);
});

test('the CSV carries the panel notes the screen shows', () => {
  assert.deepEqual(panelCsvRows(panelReport(degradedSheet('A blank would decide.'))), [
    [],
    ['Panel'],
    ['Markers', 'A: nvidia:a'],
    ['Adjudicator', 'nvidia:adj'],
    ['Agreement', ''],
    ['Degraded', 'A blank would decide.'],
    ['Note', DEAD],
    ['Note', NO_KEY],
  ]);
  assert.deepEqual(panelCsvRows(panelReport(PANEL_SHEET)).slice(-2), [['Degraded', 'No'], ['Note', 'one note']]);
  assert.deepEqual(panelCsvRows(null), []);
});

test('a blank on a one-marker sheet is said of that marker only', () => {
  const report = panelReport(degradedSheet('A blank would decide.'));
  assert.deepEqual(panelCsvColumns(report, 1), ['A: No answer', 'This marker did not answer']);
});

test('the degraded banner shows the dead marker and promises no reuse', async () => {
  const src = fileURLToPath(new URL('../src', import.meta.url));
  const { module } = await runnerImport(`${src}/PanelMarkingSummary.jsx`, { resolve: { alias: { '@': src } } });
  const html = renderToStaticMarkup(
    createElement(module.PanelMarkingSummary, { report: panelReport(degradedSheet('A blank would decide.')) }),
  );
  assert.ok(html.includes(DEAD));
  assert.ok(html.includes(NO_KEY));
  assert.ok(html.includes('Re-run the assessment to retry the panel.'));
  assert.ok(!html.includes('reused'));
});
