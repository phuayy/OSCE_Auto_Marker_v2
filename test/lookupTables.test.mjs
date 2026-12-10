// A lookup table answers for the keys written in it, and for nothing else.
//
// The app turns outside strings into words, colours and routes through small
// key -> value tables: a URL segment into a view, a server status into a label,
// a server code into a reason, a declared MIME type into a file family. Written
// as plain object literals, every one of them also answered for the names
// `Object.prototype` carries: `#/constructor` opened the `Object` function as a
// view, a status of `constructor` was "known" with no label, and a re-score
// skipped with code `toString` was explained as `function toString() { [native
// code] }`. The fix is one rule rather than a guard per call site: a table read
// with a key from outside is built by `lookupTable`, which has no prototype.
//
// The behaviour tests drive the public functions that read a table; the
// structural test at the bottom is what keeps a new table from being written
// the old way, which no per-function test could.
//
// Run with: npm run test:ui
import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { lookupTable } from '../src/lib/lookupTable.js';
import { buildRoute, parseRoute } from '../src/lib/navigation.js';
import { describeSessionStatus } from '../src/lib/sessionStatus.js';
import { canonicalStepId } from '../src/lib/processingStage.js';
import { describeVersionChange } from '../src/lib/rubricVersions.js';
import { describeRescoreResult } from '../src/lib/rescoreAction.js';
import { summarizeBulkResult } from '../src/lib/sessionSelection.js';
import { presetRange } from '../src/lib/analyticsFilters.js';
import { bestCanPlay, classifyVideoFile, codecName } from '../src/lib/uploadPreview.js';
import { occupancyPresetGlyphFigures } from '../src/lib/occupancyPresetGlyphs.js';
import { describeUploadStage } from '../src/lib/uploadTracking.js';
import { TIE_BREAK_LABELS } from '../src/lib/llmProviders.js';

// Every name a plain object inherits, plus the one with its own accessor.
const PROTOTYPE_NAMES = [...Object.getOwnPropertyNames(Object.prototype)];
assert.ok(PROTOTYPE_NAMES.includes('__proto__') && PROTOTYPE_NAMES.includes('constructor'));

const DASHBOARD = { view: 'dashboard', sessionId: null, token: null };

test('lookupTable resolves its own keys and none of Object.prototype', () => {
  const table = lookupTable({ queued: 'Queued', done: 'Done' });
  assert.equal(table.queued, 'Queued');
  assert.equal('done' in table, true);
  assert.deepEqual(Object.keys(table), ['queued', 'done']);
  assert.deepEqual({ ...table }, { queued: 'Queued', done: 'Done' });
  for (const name of PROTOTYPE_NAMES) {
    assert.equal(table[name], undefined, name);
    assert.equal(name in table, false, name);
  }
  assert.ok(Object.isFrozen(table));
});

test('a hash naming an Object.prototype member is the dashboard, not a view', () => {
  for (const name of PROTOTYPE_NAMES) {
    assert.deepEqual(parseRoute(`#/${name}`), DASHBOARD, name);
    assert.deepEqual(parseRoute(`#/${name}/abc`), DASHBOARD, name);
    assert.equal(buildRoute({ view: name }), '#/', name);
  }
});

test('a status named like an Object.prototype member is an unknown status', () => {
  assert.deepEqual(describeSessionStatus('constructor'), { label: 'Constructor', tone: 'neutral', busy: false });
  assert.deepEqual(describeSessionStatus('hasOwnProperty'), { label: 'Hasownproperty', tone: 'neutral', busy: false });
  for (const name of PROTOTYPE_NAMES) {
    const described = describeSessionStatus(name);
    assert.equal(typeof described.label, 'string', name);
    assert.equal(described.tone, 'neutral', name);
    assert.equal(described.busy, false, name);
  }
});

test('server words with no entry fall back to the generic wording', () => {
  for (const name of PROTOTYPE_NAMES) {
    assert.equal(canonicalStepId(name), name, name);
    assert.equal(describeVersionChange({ changeKind: name }), 'Changed the rubric', name);
    assert.equal(describeRescoreResult({ results: [{ ok: false, code: name }] }), '0 re-scoring, 1 skipped', name);
    assert.equal(
      summarizeBulkResult({ results: [{ ok: true, sessionId: 's1' }] }, name).message,
      '1 session processed.',
      name,
    );
    assert.equal(TIE_BREAK_LABELS[name], undefined, name);
  }
});

test('browser and file inputs with no entry read as unknown', () => {
  for (const name of PROTOTYPE_NAMES) {
    assert.ok(presetRange(name) === null, name);
    assert.equal(codecName(name), name, name);
    assert.equal(bestCanPlay([name]), '', name);
    assert.equal(classifyVideoFile({ name: 'recording', type: name, size: 1 }).family, 'other', name);
    assert.equal(occupancyPresetGlyphFigures(name), undefined, name);
    const stage = describeUploadStage({ phase: name, startedAtMs: 0, uploadedBytes: 0, totalBytes: 0 }, 0);
    assert.equal(stage.label, 'Uploading files', name);
  }
});

// --- Structural: the rule, applied to every table in src/ -------------------

const SRC = fileURLToPath(new URL('../src/', import.meta.url));

function sourceFiles(dir, prefix = '') {
  const found = [];
  for (const entry of readdirSync(dir)) {
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) {
      found.push(...sourceFiles(full, `${prefix}${entry}/`));
    } else if (/\.(js|jsx)$/.test(entry)) {
      found.push([`${prefix}${entry}`, readFileSync(full, 'utf8')]);
    }
  }
  return found;
}

function withoutComments(text) {
  return text.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
}

const FILES = sourceFiles(SRC).map(([name, text]) => [name, withoutComments(text)]);

// A module-scope constant spelled as an object: `{`, `Object.freeze({` or
// `Object.fromEntries(`. Function-scope objects are records the function
// builds and reads with keys it chose, not tables.
const TABLE_DECLARATION =
  /^(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:Object\.freeze\(\s*\{|Object\.fromEntries\(|\{)/gm;

function computedReads(text, name) {
  // `NAME[key]` with anything but a string or number literal as the key, or
  // `key in NAME`.
  const indexed = new RegExp(`(?<![\\w.$])${name}\\[(?!\\s*['"\`\\d])`);
  const membership = new RegExp(`\\bin\\s+${name}\\b`);
  return indexed.test(text) || membership.test(text);
}

function importsName(text, name) {
  const lists = [...text.matchAll(/import\s*\{([^}]*)\}\s*from/g)].map((match) => match[1]);
  return lists.some((list) => new RegExp(`(?<![\\w$])${name}(?![\\w$])`).test(list));
}

test('every table read with a computed key is a lookupTable', () => {
  const offenders = [];
  for (const [file, text] of FILES) {
    for (const match of text.matchAll(TABLE_DECLARATION)) {
      const name = match[1];
      const readers = FILES.filter(
        ([other, otherText]) => (other === file || importsName(otherText, name)) && computedReads(otherText, name),
      );
      if (readers.length > 0) {
        offenders.push(`${file}: ${name} (read in ${readers.map(([other]) => other).join(', ')})`);
      }
    }
  }
  assert.deepEqual(offenders, [], 'Build these with lookupTable({...}) from src/lib/lookupTable.js');
});

test('no object literal is indexed in place', () => {
  // `{ sm: 'max-w-sm', ... }[size]` is a table too, just an unnamed one.
  const offenders = [];
  for (const [file, text] of FILES) {
    text.split('\n').forEach((line, index) => {
      if (/\}\s*\[\s*[A-Za-z_$]/.test(line)) offenders.push(`${file}:${index + 1}: ${line.trim()}`);
    });
  }
  assert.deepEqual(offenders, [], 'Hoist the literal into a module-scope lookupTable({...})');
});
