// The ordered list the "Join into one session" form edits.
import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  DEFAULT_MAX_STITCH_PARTS,
  addParts,
  describePartDifferences,
  joinBlockReason,
  maxStitchParts,
  movePart,
  removePart,
  summarizeParts,
} from '../src/lib/joinedRecordings.js';

const MB = 1024 * 1024;
const limits = { maxVideoBytes: 100 * MB, videoExtensions: ['.mp4', '.mov'], maxStitchParts: 4 };
const file = (name, size = MB, lastModified = 1) => ({ name, size, lastModified });
const names = (items) => items.map((item) => item.file.name);
const list = (...fileNames) => addParts(fileNames.map((n, i) => file(n, MB, i + 1)), limits).items;

test('new files go in natural file-name order, with ids numbered in that order', () => {
  const { items, rejected } = addParts([file('part10.mp4', MB, 1), file('Part2.mp4', MB, 2), file('part1.mp4', MB, 3)], limits);
  assert.deepEqual(names(items), ['part1.mp4', 'Part2.mp4', 'part10.mp4']);
  assert.deepEqual(items.map((item) => item.id), ['part-1', 'part-2', 'part-3']);
  assert.deepEqual(rejected, []);
});

test('files added later are appended after what is there, never re-sorted into it', () => {
  const first = list('b.mp4', 'c.mp4');
  const { items } = addParts([file('a.mp4', MB, 9)], limits, first);
  assert.deepEqual(names(items), ['b.mp4', 'c.mp4', 'a.mp4']);
});

test('a file already in the list (same name, size, date) is skipped, also within one pick', () => {
  const first = list('a.mp4');
  const { items, rejected } = addParts([file('a.mp4', MB, 1), file('b.mp4', MB, 2), file('b.mp4', MB, 2)], limits, first);
  assert.deepEqual(names(items), ['a.mp4', 'b.mp4']);
  assert.deepEqual(rejected.map((r) => [r.name, r.reason]), [['a.mp4', 'Already in the list.'], ['b.mp4', 'Already in the list.']]);
});

test('the same name with another size or date is a different file', () => {
  const { items } = addParts([file('a.mp4', MB, 1), file('a.mp4', 2 * MB, 1), file('a.mp4', MB, 2)], limits);
  assert.equal(items.length, 3);
});

test('unacceptable recordings are refused with the upload form\'s own reason', () => {
  const { items, rejected } = addParts([file('notes.txt'), file('big.mp4', 101 * MB), file('empty.mp4', 0), file('ok.mp4')], limits);
  assert.deepEqual(names(items), ['ok.mp4']);
  assert.deepEqual(rejected.map((r) => r.name).sort(), ['big.mp4', 'empty.mp4', 'notes.txt']);
  assert.ok(rejected.every((r) => r.reason));
});

test('ids continue past the highest one after a removal', () => {
  const three = list('a.mp4', 'b.mp4', 'c.mp4');
  const two = removePart(three, 'part-2');
  const { items } = addParts([file('d.mp4', MB, 9)], limits, two);
  assert.deepEqual(items.map((i) => i.id), ['part-1', 'part-3', 'part-4']);
});

test('a caller that passes nextSerial back never sees an id reused for another file', () => {
  // The dashboard keys each part's container details by id; reusing a removed
  // tail's id would hand its duration and codec to the next file dropped.
  const first = addParts([file('a.mp4', MB, 1), file('b.mp4', MB, 2)], limits);
  assert.equal(first.nextSerial, 3);
  const withoutTail = removePart(first.items, 'part-2');
  const second = addParts([file('c.mp4', MB, 3)], limits, withoutTail, { nextSerial: first.nextSerial });
  assert.deepEqual(second.items.map((i) => i.id), ['part-1', 'part-3']);
  assert.equal(second.nextSerial, 4);
  // A rejected file takes no id.
  const third = addParts([file('c.mp4', MB, 3)], limits, second.items, { nextSerial: second.nextSerial });
  assert.equal(third.nextSerial, 4);
});

test('no files, or null, adds nothing', () => {
  assert.deepEqual(addParts([], limits).items, []);
  assert.deepEqual(addParts(null, limits).items, []);
});

test('movePart reorders and leaves the input alone', () => {
  const original = list('a.mp4', 'b.mp4', 'c.mp4');
  assert.deepEqual(names(movePart(original, 0, 2)), ['b.mp4', 'c.mp4', 'a.mp4']);
  assert.deepEqual(names(movePart(original, 2, 0)), ['c.mp4', 'a.mp4', 'b.mp4']);
  assert.deepEqual(names(original), ['a.mp4', 'b.mp4', 'c.mp4']);
});

test('movePart out of bounds, or to the same place, returns the same list', () => {
  const original = list('a.mp4', 'b.mp4');
  for (const [from, to] of [[0, 0], [-1, 0], [0, 2], [2, 0], [0.5, 1], [0, NaN]]) {
    assert.equal(movePart(original, from, to), original);
  }
});

test('removePart drops one id; an unknown id changes nothing', () => {
  const original = list('a.mp4', 'b.mp4');
  assert.deepEqual(names(removePart(original, 'part-1')), ['b.mp4']);
  assert.deepEqual(names(removePart(original, 'nope')), ['a.mp4', 'b.mp4']);
});

test('block reasons: fewer than two, more than the server allows, else none', () => {
  assert.match(joinBlockReason([], limits), /at least 2/);
  assert.match(joinBlockReason(list('a.mp4'), limits), /at least 2/);
  assert.equal(joinBlockReason(list('a.mp4', 'b.mp4'), limits), null);
  assert.equal(joinBlockReason(list('a.mp4', 'b.mp4', 'c.mp4', 'd.mp4'), limits), null);
  assert.match(joinBlockReason(list('a.mp4', 'b.mp4', 'c.mp4', 'd.mp4', 'e.mp4'), limits), /at most 4.*remove 1/);
});

test('the part limit falls back to 20 when the server does not say', () => {
  assert.equal(maxStitchParts({ maxStitchParts: null }), DEFAULT_MAX_STITCH_PARTS);
  assert.equal(maxStitchParts(null), 20);
  assert.equal(maxStitchParts({ maxStitchParts: 7 }), 7);
  const many = addParts(Array.from({ length: 21 }, (_, i) => file(`p${i}.mp4`, MB, i)), { ...limits, maxStitchParts: null }).items;
  assert.match(joinBlockReason(many, {}), /at most 20/);
  assert.equal(joinBlockReason(many.slice(0, 20), {}), null);
});

test('summary: count and size always, total length only when every part has one', () => {
  const parts = list('a.mp4', 'b.mp4');
  assert.deepEqual(summarizeParts(parts), { count: 2, totalBytes: 2 * MB, totalSeconds: null, durationLabel: null });
  assert.equal(summarizeParts(parts, { 'part-1': { durationSeconds: 60 } }).totalSeconds, null);
  const full = summarizeParts(parts, { 'part-1': { durationSeconds: 60 }, 'part-2': { durationSeconds: 125 } });
  assert.equal(full.totalSeconds, 185);
  assert.ok(full.durationLabel);
  assert.equal(summarizeParts([]).totalSeconds, null);
});

const info = (codec, width, height, rotation = 0) => ({
  durationSeconds: 10,
  tracks: [{ handler: 'vide', codec, width, height, rotation }, { handler: 'soun', codec: 'mp4a' }],
});

test('differences: identical, unknown or a single readable part say nothing', () => {
  assert.equal(describePartDifferences([info('avc1', 1280, 720), info('avc1', 1280, 720)]), '');
  assert.equal(describePartDifferences([info('avc1', 1280, 720), null]), '');
  assert.equal(describePartDifferences([null, null]), '');
  assert.equal(describePartDifferences([]), '');
  assert.equal(describePartDifferences([{ tracks: [] }, info('avc1', 1, 1)]), '');
});

test('differences name what differs and say the join re-encodes', () => {
  const text = describePartDifferences([info('avc1', 1280, 720), info('hvc1', 1280, 720)]);
  assert.match(text, /^These recordings differ \(codec\)\. They will be joined by re-encoding, which takes longer\.$/);
  assert.match(describePartDifferences([info('avc1', 1280, 720), info('avc1', 1920, 1080)]), /\(frame size\)/);
  assert.match(describePartDifferences([info('avc1', 1280, 720), info('hvc1', 1920, 1080, 90)]), /\(codec, frame size, rotation\)/);
});

test('rotation is applied before frame sizes are compared', () => {
  // Stored 720x1280 turned 90 degrees shows as 1280x720: same frame, only the rotation differs.
  assert.match(describePartDifferences([info('avc1', 1280, 720), info('avc1', 720, 1280, 90)]), /\(rotation\)/);
});
