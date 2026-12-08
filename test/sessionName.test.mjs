// The browser half of the session-name rule. The Python half is
// fastapi_backend/tests/test_session_names.py; both read the same fixture.

import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import {
  SESSION_NAME_MAX_LENGTH,
  normalizeSessionName,
  sessionNameKey,
  validateSessionName,
} from '../src/lib/sessionName.js';

const CASES = JSON.parse(
  readFileSync(new URL('./fixtures/session_names.json', import.meta.url), 'utf8'),
);

test('the limit is 80', () => {
  assert.equal(SESSION_NAME_MAX_LENGTH, 80);
});

test('fixture is substantial', () => {
  assert.ok(CASES.length >= 12);
});

for (const c of CASES) {
  test(`parity: ${JSON.stringify(c.input).slice(0, 30)}`, () => {
    assert.equal(normalizeSessionName(c.input), c.normalized);
    assert.equal(sessionNameKey(c.input), c.key);
    const result = validateSessionName(c.input);
    if (c.error) {
      assert.deepEqual(result, { ok: false, error: c.error });
    } else {
      assert.deepEqual(result, { ok: true, name: c.normalized });
    }
  });
}

test('null and undefined normalise to empty', () => {
  assert.equal(normalizeSessionName(null), '');
  assert.equal(normalizeSessionName(undefined), '');
});
