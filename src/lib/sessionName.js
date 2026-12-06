// What a session name is — the browser half of
// fastapi_backend/app/domain/session_names.py. Both are pinned to
// test/fixtures/session_names.json. Python's str.casefold is the authority;
// JS has no casefold, so the key is lower-cased with the one full-case fold
// that matters for names ('ß' -> 'ss') applied by hand.

export const SESSION_NAME_MAX_LENGTH = 80;

const REQUIRED = 'Session name is required.';
const CONTROL = 'Session name cannot contain control characters.';

// Unicode "Other, control" and "Other, format" — except \t \n \r, which are
// whitespace and get collapsed.
const FORBIDDEN = /[\p{Cc}\p{Cf}]/u;

export function normalizeSessionName(raw) {
  const text = String(raw ?? '')
    .normalize('NFC')
    .replace(/\s+/gu, ' ')
    .trim();
  // Count code points, as Python does, not UTF-16 units.
  return Array.from(text).slice(0, SESSION_NAME_MAX_LENGTH).join('').trim();
}

export function sessionNameKey(name) {
  return normalizeSessionName(name).toLowerCase().replace(/ß/gu, 'ss');
}

export function validateSessionName(raw) {
  const name = normalizeSessionName(raw);
  if (!name) return { ok: false, error: REQUIRED };
  for (const char of String(raw)) {
    if (!'\t\n\r'.includes(char) && FORBIDDEN.test(char)) {
      return { ok: false, error: CONTROL };
    }
  }
  return { ok: true, name };
}
