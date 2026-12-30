// Inline rename of a session in the saved-sessions list, as pure state keyed
// by session id. A row is only in the state while it has something to say: a
// draft (the user is typing), a saving flag, or an error. Otherwise the
// server's name is what the input shows, so a rename from another tab or
// user reaches the field on the next refresh. Nothing here imports React.

import { normalizeSessionName, validateSessionName } from './sessionName.js';

export function createRenameState() {
  return {};
}

function patch(state, id, changes) {
  const next = { ...(state[id] || {}), ...changes };
  if (next.draft === undefined) delete next.original;
  const rest = { ...state };
  if (next.draft === undefined && !next.saving && !next.error) {
    delete rest[id];
    return rest;
  }
  return { ...rest, [id]: next };
}

export function beginEdit(state, id, serverName) {
  const current = state[id];
  if (current?.draft !== undefined) return state;
  const original = String(serverName ?? '');
  return patch(state, id, { draft: original, original });
}

export function editDraft(state, id, text) {
  return patch(state, id, { draft: String(text ?? ''), error: undefined });
}

export function cancelEdit(state, id) {
  return patch(state, id, { draft: undefined, error: undefined });
}

// What blur should do with the draft:
//   none     nothing to send (not editing, or the name is the server's or the
//            one the edit began with, which may have been renamed elsewhere since)
//   revert   blank: put the server's name back, no request
//   invalid  the text breaks a rule: keep it, show `error`, no request
//   save     send `name` (already normalised)
export function commitPlan(state, id, serverName) {
  const { draft, original } = state[id] || {};
  if (draft === undefined) return { action: 'none' };
  const verdict = validateSessionName(draft);
  if (!verdict.ok) {
    return normalizeSessionName(draft) ? { action: 'invalid', error: verdict.error } : { action: 'revert' };
  }
  if ([serverName, original].some((name) => verdict.name === normalizeSessionName(name))) return { action: 'none' };
  return { action: 'save', name: verdict.name };
}

export function markSaving(state, id) {
  return patch(state, id, { saving: true, error: undefined });
}

export function resolveSaved(state, id) {
  return patch(state, id, { draft: undefined, saving: false, error: undefined });
}

export function resolveFailed(state, id, message, { keepDraft = false } = {}) {
  return patch(state, id, {
    ...(keepDraft ? {} : { draft: undefined }),
    saving: false,
    error: String(message || 'Failed to rename session.'),
  });
}

export function displayValue(state, id, serverName) {
  const draft = state[id]?.draft;
  return draft !== undefined ? draft : String(serverName ?? '');
}

export function rowError(state, id) {
  return state[id]?.error || '';
}

export function isSaving(state, id) {
  return Boolean(state[id]?.saving);
}
