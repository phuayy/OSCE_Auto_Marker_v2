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
