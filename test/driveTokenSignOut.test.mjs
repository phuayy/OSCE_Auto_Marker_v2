// Signing out of the app (or the session expiring) drops the tab's Google
// Drive access: the next marker to sign in at a shared PC must never be
// handed the previous one's drive.readonly token without a Google prompt.
// The DOM doubles are installed before the modules load, so this file imports
// them dynamically.
import assert from 'node:assert/strict';
import { test } from 'node:test';

function installDom() {
  const store = new Map();
  const listeners = new Map();
  globalThis.window = globalThis;
  globalThis.sessionStorage = {
    getItem: (key) => (store.has(key) ? store.get(key) : null),
    setItem: (key, value) => store.set(key, String(value)),
    removeItem: (key) => store.delete(key),
  };
  globalThis.location = { origin: 'http://app.test', hash: '#/' };
  globalThis.addEventListener = (type, listener) => listeners.set(type, [...(listeners.get(type) || []), listener]);
  globalThis.removeEventListener = () => {};
  globalThis.dispatchEvent = (event) => (listeners.get(event.type) || []).forEach((listener) => listener(event));
  if (!globalThis.CustomEvent) globalThis.CustomEvent = class extends Event {};
  globalThis.fetch = async () => new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } });
  // Google Identity Services: hands out the token of whoever is signed in to Google now.
  let googleUser = 'alice';
  const prompts = [];
  const revoked = [];
  globalThis.document = {
    createElement: () => ({}),
    head: { appendChild: (element) => queueMicrotask(() => element.onload()) },
  };
  globalThis.google = {
    accounts: {
      oauth2: {
        initTokenClient: ({ callback }) => ({
          requestAccessToken: ({ prompt }) => {
            prompts.push(prompt);
            callback({ access_token: `drive-token-of-${googleUser}`, expires_in: 3599 });
          },
        }),
        revoke: (token, done) => {
          revoked.push(token);
          done?.();
        },
      },
    },
  };
  return { setGoogleUser: (user) => { googleUser = user; }, prompts, revoked };
}

const dom = installDom();
const auth = await import('../src/auth.js');
const { driveTokenSource } = await import('../src/lib/googleAuth.js');
const config = { clientId: 'client.apps.googleusercontent.com', scope: 'https://www.googleapis.com/auth/drive.readonly' };

test('signing out forgets and revokes the Drive token, so the next account asks Google again', async () => {
  auth.setStoredAuth({ token: 'bearer-A', expiresAt: Date.now() + 3600e3, username: 'alice' });
  assert.equal(await driveTokenSource(config).getAccessToken(), 'drive-token-of-alice');

  auth.logout();
  assert.deepEqual(dom.revoked, ['drive-token-of-alice']);

  auth.setStoredAuth({ token: 'bearer-B', expiresAt: Date.now() + 3600e3, username: 'bob' });
  dom.setGoogleUser('bob');
  assert.equal(await driveTokenSource(config).getAccessToken(), 'drive-token-of-bob');
  assert.deepEqual(dom.prompts, ['consent', 'consent']);
});

test('an expired session drops the Drive token too', async () => {
  assert.equal(await driveTokenSource(config).getAccessToken(), 'drive-token-of-bob');
  window.dispatchEvent(new CustomEvent('osce:auth:expired'));
  dom.setGoogleUser('carol');
  assert.equal(await driveTokenSource(config).getAccessToken(), 'drive-token-of-carol');
});

// A batch of Drive recordings keeps running after the sign-out and still holds
// the old source's getAccessToken (lib/batchUpload.js). That source belongs to
// the person who left: it must not ask Google again on whoever's behalf is next.
test('a source dropped at sign-out never asks Google again', async () => {
  const held = driveTokenSource(config).getAccessToken;
  await held();
  auth.logout();
  const prompts = dom.prompts.length;
  dom.setGoogleUser('dave');
  await assert.rejects(held(), /signed out/);
  assert.equal(dom.prompts.length, prompts);
});
