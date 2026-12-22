// The Google access-token cache: a token is reused while it has a minute left,
// and asked for again otherwise (one popup per hour, not per recording).
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createDriveTokenSource, pickedDocsToIds } from '../src/lib/googleAuth.js';

test('a token is reused until a minute before it expires', async () => {
  let now = 0;
  const issued = [];
  const source = createDriveTokenSource({
    now: () => now,
    request: async ({ prompt }) => {
      issued.push(prompt);
      return { accessToken: `t${issued.length}`, expiresInSeconds: 3600 };
    },
  });

  assert.equal(await source.getAccessToken(), 't1');
  now = 3000 * 1000;
  assert.equal(await source.getAccessToken(), 't1');
  now = 3541 * 1000;
  assert.equal(await source.getAccessToken(), 't2');
  // The first ask may show the consent screen; later ones renew silently.
  assert.deepEqual(issued, ['consent', '']);
});

test('concurrent asks share one request', async () => {
  let calls = 0;
  const source = createDriveTokenSource({
    now: () => 0,
    request: async () => {
      calls += 1;
      return { accessToken: 't', expiresInSeconds: 3600 };
    },
  });

  await Promise.all([source.getAccessToken(), source.getAccessToken()]);
  assert.equal(calls, 1);
});

test('a refused sign-in is not cached', async () => {
  let attempt = 0;
  const source = createDriveTokenSource({
    now: () => 0,
    request: async () => {
      attempt += 1;
      if (attempt === 1) throw new Error('popup_closed');
      return { accessToken: 't', expiresInSeconds: 3600 };
    },
  });

  await assert.rejects(source.getAccessToken(), /popup_closed/);
  assert.equal(await source.getAccessToken(), 't');
});

test('signing out forgets the token', async () => {
  let calls = 0;
  const source = createDriveTokenSource({
    now: () => 0,
    request: async () => ({ accessToken: `t${++calls}`, expiresInSeconds: 3600 }),
  });
  await source.getAccessToken();
  source.forget();
  assert.equal(await source.getAccessToken(), 't2');
});

test('the Picker answer becomes Drive ids, keeping only well-formed ones', () => {
  assert.deepEqual(
    pickedDocsToIds({ action: 'picked', docs: [{ id: 'A'.repeat(20) }, { id: '../x' }, {}] }),
    ['A'.repeat(20)],
  );
  assert.deepEqual(pickedDocsToIds({ action: 'cancel' }), []);
  assert.deepEqual(pickedDocsToIds(null), []);
});

test('reset forgets the token and the consent, and revokes the token', async () => {
  const prompts = [];
  const revoked = [];
  const source = createDriveTokenSource({
    now: () => 0,
    revoke: (token) => revoked.push(token),
    request: async ({ prompt }) => {
      prompts.push(prompt);
      return { accessToken: `t${prompts.length}`, expiresInSeconds: 3600 };
    },
  });

  assert.equal(await source.getAccessToken(), 't1');
  source.reset();
  assert.deepEqual(revoked, ['t1']);
  // The next person gets the consent screen (and Google's account chooser).
  assert.equal(await source.getAccessToken(), 't2');
  assert.deepEqual(prompts, ['consent', 'consent']);
});

test('an ask that lands after reset is neither cached nor handed on', async () => {
  let answer;
  const revoked = [];
  let calls = 0;
  const source = createDriveTokenSource({
    now: () => 0,
    revoke: (token) => revoked.push(token),
    request: ({ prompt }) => {
      calls += 1;
      if (calls === 1) return new Promise((resolve) => { answer = resolve; });
      return Promise.resolve({ accessToken: `fresh-${prompt}`, expiresInSeconds: 3600 });
    },
  });

  const stale = source.getAccessToken();
  source.reset();
  answer({ accessToken: 'previous-person', expiresInSeconds: 3600 });
  await assert.rejects(stale);
  assert.deepEqual(revoked, ['previous-person']);
  assert.equal(await source.getAccessToken(), 'fresh-consent');
});

test('a revoke that throws does not break reset', async () => {
  const source = createDriveTokenSource({
    now: () => 0,
    revoke: () => { throw new Error('gis not loaded'); },
    request: async () => ({ accessToken: 't', expiresInSeconds: 3600 }),
  });
  await source.getAccessToken();
  assert.doesNotThrow(() => source.reset());
});
