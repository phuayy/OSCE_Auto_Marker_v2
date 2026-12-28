// What a score sheet's `warnings` mean, in words an examiner can act on.
//
// A scorer that could not get a clean answer still writes the sheet, fills the
// gap itself (a "No", a "None", no evidence time) and records why in
// `warnings`, in the validator's own wording. This module names the criteria
// and says what to check. A warning it has no sentence for is returned as it
// stands: better plain validator text than a mark nobody knows is a guess.
//
// Pure; see test/sheetWarnings.test.mjs. The wording it reads is written by
// check_output in scripts/content_marking.py and nvidia_osce_communication.py,
// and match_criteria_answers in core/scorer_utils.py.

import { lookupTable } from './lookupTable.js';

const UNANSWERED = 'unanswered';
const MAX_LABEL = 60;

function sheetWarningTexts(sheet) {
  return (Array.isArray(sheet?.warnings) ? sheet.warnings : []).map((item) => String(item ?? '').trim()).filter(Boolean);
}

// `Criterion 7 (...)` carries the rubric's id, `criteria[2]` the position.
const byId = (id) => (criteria) => {
  const index = criteria.findIndex((item) => String(item?.id ?? '') === id);
  return index >= 0 ? index : Number(id) - 1;
};
const byPosition = (position) => () => Number(position) - 1;

const PER_CRITERION = [
  [/^Criterion (\d+) \(.*\) (?:has no answer|was answered \d+ times)/s, UNANSWERED, byId],
  [/^criteria\[(\d+)\](?: value must be|\.score_label must be)/, UNANSWERED, byPosition],
  [/^criteria\[(\d+)\](?: missing reason|\.evidence must contain)/, 'reason', byPosition],
  [/^criteria\[(\d+)\](?: missing or invalid timestamp|\.timestamp must be)/, 'time', byPosition],
  [/^criteria\[(\d+)\][ .]timestamp \S+ is after the end/, 'late', byPosition],
];

const NOTE_NAMES = lookupTable({ keep: 'Keep', start: 'Start', stop: 'Stop' });

function wholeSheet(text) {
  if (/^criteria item \d+ /.test(text)) return 'An answer from the AI did not match any one criterion, so it was not used.';
  if (/^Criteria count must match/.test(text)) return 'The AI did not give exactly one answer for each criterion.';
  const quoted = /^keep_start_stop\.(keep|start|stop) must be coaching feedback/.exec(text);
  if (quoted) {
    return `The "${NOTE_NAMES[quoted[1]]}" feedback may quote the recording, name a speaker or give a time. Check it before the student sees it.`;
  }
  const missing = /^keep_start_stop\.(keep|start|stop) must contain/.exec(text);
  if (missing) return `The AI wrote no "${NOTE_NAMES[missing[1]]}" feedback.`;
  if (/^Field 'keep_start_stop' must be/.test(text)) return 'The AI wrote no Keep / Start / Stop feedback.';
  if (/^Field 'overall_summary' must be/.test(text)) return 'The AI wrote no overall summary.';
  if (/^Repair attempt \d+ failed/.test(text)) return 'The AI was asked to correct its answers, but the request failed.';
  return text;
}

function nameCriteria(indexes, criteria) {
  const names = [...indexes].sort((a, b) => a - b).map((index) => {
    const item = criteria[index];
    const label = String(item?.label ?? '').trim();
    const short = label.length > MAX_LABEL ? `${label.slice(0, MAX_LABEL - 1).trimEnd()}…` : label;
    return `${item?.id ?? index + 1}${short ? ` ("${short}")` : ''}`;
  });
  const list = names.length > 1 ? `${names.slice(0, -1).join(', ')} and ${names.at(-1)}` : names[0];
  return `${names.length > 1 ? 'criteria' : 'criterion'} ${list}`;
}

function criterionSentence(kind, indexes, criteria, placeholder) {
  const named = nameCriteria(indexes, criteria);
  const it = indexes.size > 1 ? 'they were' : 'it was';
  if (kind === UNANSWERED) return `The AI gave no usable answer for ${named}, so ${it} recorded as ${placeholder}.`;
  if (kind === 'reason') return `The AI gave no reason for its mark on ${named}.`;
  if (kind === 'time') return `The AI gave no usable evidence time for ${named}.`;
  return `The AI's evidence time for ${named} was after the end of the recording, so it was removed.`;
}

/**
 * The sheet's warnings as sentences, one per kind, each naming its criteria.
 * `placeholder` is the mark the scorer writes for a missing answer; `covered`
 * holds the indexes of criteria whose missing answer the view already explains.
 */
export function describeSheetWarnings(sheet, { placeholder = 'No', covered = new Set() } = {}) {
  const criteria = Array.isArray(sheet?.criteria) ? sheet.criteria : [];
  // A sentence, or a kind and the set of criteria it is about.
  const notes = new Map();
  for (const text of sheetWarningTexts(sheet)) {
    let found = null;
    for (const [pattern, kind, locate] of PER_CRITERION) {
      const match = pattern.exec(text);
      if (match) {
        found = [kind, locate(match[1])(criteria)];
        break;
      }
    }
    if (!found) {
      notes.set(wholeSheet(text), null);
    } else if (!(found[0] === UNANSWERED && covered.has(found[1]))) {
      notes.set(found[0], (notes.get(found[0]) ?? new Set()).add(found[1]));
    }
  }
  return [...notes].map(([note, indexes]) =>
    indexes ? criterionSentence(note, indexes, criteria, placeholder) : note,
  );
}
