// An invitation or reset token is a credential: it travels in the JSON body of
// the public endpoints, never in the request path, which the server's access
// log (and any reverse proxy's) writes verbatim.
import assert from 'node:assert/strict';
import { afterEach, beforeEach, test } from 'node:test';
import {
  acceptInvitationRequest,
  confirmPasswordReset,
  fetchInvitation,
  fetchPasswordReset,
} from '../src/auth.js';

const TOKEN = 'Qm9ndXNJbnZpdGVUb2tlbjEyMzQ1Njc4OTBhYmNkZWZnaGlqaw';
const originalWindow = globalThis.window;
const originalFetch = globalThis.fetch;
let requests;

beforeEach(() => {
  requests = [];
  const fakeFetch = async (input, init = {}) => {
    requests.push({ url: String(input instanceof Request ? input.url : input), init });
    return new Response(JSON.stringify({ ok: true, valid: true }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  };
  globalThis.window = { location: { origin: 'https://osce.example' }, fetch: fakeFetch };
  globalThis.fetch = fakeFetch;
});

afterEach(() => {
  globalThis.window = originalWindow;
  globalThis.fetch = originalFetch;
});

const CASES = [
  ['fetchInvitation', () => fetchInvitation(TOKEN), '/api/auth/invitations/describe', {}],
  ['acceptInvitationRequest', () => acceptInvitationRequest(TOKEN, { password: 'pw-123456789', displayName: 'A' }),
    '/api/auth/invitations/accept', { password: 'pw-123456789', displayName: 'A' }],
  ['fetchPasswordReset', () => fetchPasswordReset(TOKEN), '/api/auth/password-reset/describe', {}],
  ['confirmPasswordReset', () => confirmPasswordReset(TOKEN, 'pw-123456789'),
    '/api/auth/password-reset/confirm', { password: 'pw-123456789' }],
];

for (const [name, call, path, fields] of CASES) {
  test(`${name} posts the token in the body, not the URL`, async () => {
    await call();
    assert.equal(requests.length, 1);
    const { url, init } = requests[0];
    assert.ok(!url.includes(TOKEN), url);
    assert.equal(new URL(url, 'https://osce.example').pathname, path);
    assert.equal(String(init.method).toUpperCase(), 'POST');
    assert.deepEqual(JSON.parse(init.body), { token: TOKEN, ...fields });
  });
}
