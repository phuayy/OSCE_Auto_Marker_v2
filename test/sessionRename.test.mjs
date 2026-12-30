import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import {
  beginEdit,
  cancelEdit,
  commitPlan,
  createRenameState,
  displayValue,
  editDraft,
  isSaving,
  markSaving,
  resolveFailed,
  resolveSaved,
  rowError,
} from '../src/lib/sessionRename.js';
import { SESSION_NAME_MAX_LENGTH } from '../src/lib/sessionName.js';

test('the server name wins when the row is not being edited, including after a refresh', () => {
  const state = createRenameState();
  assert.equal(displayValue(state, 'a', 'Old'), 'Old');
  assert.equal(displayValue(state, 'a', 'Renamed elsewhere'), 'Renamed elsewhere');
  assert.equal(displayValue(state, 'a', undefined), '');
});

test('the typed text is kept while editing, even if the server name changes', () => {
  let state = beginEdit(createRenameState(), 'a', 'Old');
  state = editDraft(state, 'a', 'Mine');
  assert.equal(displayValue(state, 'a', 'Changed by someone'), 'Mine');
  assert.equal(displayValue(state, 'b', 'Other'), 'Other');
});

test('operations are immutable', () => {
  const s0 = createRenameState();
  const s1 = beginEdit(s0, 'a', 'Old');
  assert.notEqual(s0, s1);
  assert.deepEqual(s0, {});
});

test('a blank commit reverts without a request', () => {
  const state = editDraft(beginEdit(createRenameState(), 'a', 'Old'), 'a', '   ');
  assert.deepEqual(commitPlan(state, 'a', 'Old'), { action: 'revert' });
  assert.equal(displayValue(cancelEdit(state, 'a'), 'a', 'Old'), 'Old');
});

test('an unchanged commit does nothing', () => {
  const state = editDraft(beginEdit(createRenameState(), 'a', 'Old'), 'a', '  Old ');
  assert.deepEqual(commitPlan(state, 'a', 'Old'), { action: 'none' });
  assert.deepEqual(commitPlan(createRenameState(), 'a', 'Old'), { action: 'none' });
});

test('a case-only change is a rename', () => {
  const state = editDraft(beginEdit(createRenameState(), 'a', 'old'), 'a', 'Old');
  assert.deepEqual(commitPlan(state, 'a', 'old'), { action: 'save', name: 'Old' });
});

test('a changed name is normalised before it is saved', () => {
  const state = editDraft(beginEdit(createRenameState(), 'a', 'Old'), 'a', '  New   name ');
  assert.deepEqual(commitPlan(state, 'a', 'Old'), { action: 'save', name: 'New name' });
});

test('a control character keeps the draft and shows the validation error', () => {
  let state = editDraft(beginEdit(createRenameState(), 'a', 'Old'), 'a', 'Bad\u0007name');
  const plan = commitPlan(state, 'a', 'Old');
  assert.equal(plan.action, 'invalid');
  assert.match(plan.error, /control/);
  state = resolveFailed(state, 'a', plan.error, { keepDraft: true });
  assert.equal(displayValue(state, 'a', 'Old'), 'Bad\u0007name');
  assert.equal(rowError(state, 'a'), plan.error);
});

test('a failure reverts the draft to the server value and exposes the error', () => {
  let state = editDraft(beginEdit(createRenameState(), 'a', 'Old'), 'a', 'Dup');
  state = markSaving(state, 'a');
  assert.equal(isSaving(state, 'a'), true);
  assert.equal(displayValue(state, 'a', 'Old'), 'Dup');
  state = resolveFailed(state, 'a', 'Name already in use.');
  assert.equal(isSaving(state, 'a'), false);
  assert.equal(displayValue(state, 'a', 'Old'), 'Old');
  assert.equal(rowError(state, 'a'), 'Name already in use.');
});

test('success clears the draft, the error and the busy flag', () => {
  let state = resolveFailed(markSaving(beginEdit(createRenameState(), 'a', 'Old'), 'a'), 'a', 'x');
  state = editDraft(beginEdit(state, 'a', 'Old'), 'a', 'New');
  state = resolveSaved(markSaving(state, 'a'), 'a');
  assert.equal(rowError(state, 'a'), '');
  assert.equal(isSaving(state, 'a'), false);
  assert.equal(displayValue(state, 'a', 'New'), 'New');
  assert.equal(displayValue(state, 'a', 'Server'), 'Server');
});

test('typing clears the row error; cancel clears draft and error', () => {
  let state = resolveFailed(createRenameState(), 'a', 'boom');
  assert.equal(rowError(state, 'a'), 'boom');
  state = editDraft(beginEdit(state, 'a', 'Old'), 'a', 'x');
  assert.equal(rowError(state, 'a'), '');
  state = cancelEdit(state, 'a');
  assert.equal(displayValue(state, 'a', 'Old'), 'Old');
});

test('saving is tracked per row', () => {
  let state = markSaving(markSaving(createRenameState(), 'a'), 'b');
  state = resolveSaved(state, 'a');
  assert.equal(isSaving(state, 'a'), false);
  assert.equal(isSaving(state, 'b'), true);
});

test('the field limit is the session name limit', () => {
  assert.equal(SESSION_NAME_MAX_LENGTH, 80);
});

test('the dashboard input is gated by ownership and limited in length', () => {
  const dashboard = readFileSync(new URL('../src/OSCEAiMarkerMockup.jsx', import.meta.url), 'utf8');
  const card = readFileSync(new URL('../src/dashboard/SessionCard.jsx', import.meta.url), 'utf8');
  for (const src of [dashboard, card]) {
    assert.equal(src.includes('sessionNameDrafts'), false);
    assert.equal(src.includes('renamingSessionId'), false);
  }
  assert.match(card, /maxLength=\{SESSION_NAME_MAX_LENGTH\}/);
  assert.match(card, /disabled=\{nameSaving \|\| !mayMutate\}/);
  assert.match(dashboard, /mayMutate=\{canMutateSession\(authUser, sessionEntry\)\}/);
});

test('Escape cancels without the blur it triggers saving the draft', () => {
  // Found in a browser pass: Escape queued cancelEdit, then blur() ran
  // synchronously with the render's stale renameState and saved the draft.
  // The cancel has to be visible to that blur without waiting for a render.
  const dashboard = readFileSync(new URL('../src/OSCEAiMarkerMockup.jsx', import.meta.url), 'utf8');
  const card = readFileSync(new URL('../src/dashboard/SessionCard.jsx', import.meta.url), 'utf8');
  assert.match(card, /onBlur=\{onNameCommit\}/);
  const at = card.indexOf("event.key === 'Escape'");
  assert.ok(at > 0, 'the rename field handles Escape');
  const escape = card.slice(at, at + 200);
  assert.match(escape, /onNameCancel\(\)/);
  assert.ok(escape.indexOf('onNameCancel()') < escape.indexOf('.blur()'), 'mark before blurring');
  assert.match(dashboard, /onNameCommit=\{\(\) => commitSessionRename\(sessionEntry\)\}/);
  assert.match(dashboard, /cancelledRenameRef\.current = sessionEntry\.id/);
  const commit = dashboard.slice(dashboard.indexOf('function commitSessionRename'), dashboard.indexOf('function commitSessionRename') + 400);
  assert.match(commit, /cancelledRenameRef\.current === sessionEntry\.id/);
});

test('leaving the field without changing it sends nothing, even after a rename elsewhere', () => {
  const focused = beginEdit(createRenameState(), 'a', 'Old');
  assert.deepEqual(commitPlan(focused, 'a', 'Renamed elsewhere'), { action: 'none' });
  const typedBack = editDraft(editDraft(focused, 'a', 'Olds'), 'a', 'Old ');
  assert.deepEqual(commitPlan(typedBack, 'a', 'Renamed elsewhere'), { action: 'none' });
  assert.equal(displayValue(cancelEdit(focused, 'a'), 'a', 'Renamed elsewhere'), 'Renamed elsewhere');
});

test('a real edit still wins over a rename made elsewhere meanwhile', () => {
  const state = editDraft(beginEdit(createRenameState(), 'a', 'Old'), 'a', 'Mine');
  assert.deepEqual(commitPlan(state, 'a', 'Renamed elsewhere'), { action: 'save', name: 'Mine' });
});

test('putting the original name back in a later edit is a rename', () => {
  const left = cancelEdit(beginEdit(createRenameState(), 'a', 'Old'), 'a');
  const again = editDraft(beginEdit(left, 'a', 'Renamed elsewhere'), 'a', 'Old');
  assert.deepEqual(commitPlan(again, 'a', 'Renamed elsewhere'), { action: 'save', name: 'Old' });
});

test('text typed after a save landed is not compared with the name the finished edit began at', () => {
  // Refocused while saving: the finished save clears the draft under the focused field.
  let state = markSaving(editDraft(beginEdit(createRenameState(), 'a', 'Old'), 'a', 'New'), 'a');
  state = resolveSaved(beginEdit(state, 'a', 'Old'), 'a');
  state = editDraft(state, 'a', 'Old');
  assert.deepEqual(commitPlan(state, 'a', 'New'), { action: 'save', name: 'Old' });
});
