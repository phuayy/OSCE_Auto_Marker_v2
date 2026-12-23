// The server ends an open change stream when the sign-in behind it runs out.
// The page must then show the sign-in screen: with no stream left, nothing else
// would make a request, and it would sit on stale data as if it were live.
import assert from 'node:assert/strict';
import { afterEach, beforeEach, mock, test } from 'node:test';

const page = new EventTarget();
const storage = new Map();
Object.assign(page, {
  location: { origin: 'https://osce.example' },
  sessionStorage: {
    getItem: (key) => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value),
    removeItem: (key) => storage.delete(key),
  },
});
// The module registers its auth listeners when it loads.
globalThis.window = page;

const { setStoredAuth, clearStoredAuth } = await import('../src/auth.js');
const { subscribeToChanges, resetChangeStream } = await import('../src/changeStream.js');

let streams;
let signedOut;
let unsubscribe;
const count = () => { signedOut += 1; };
const settle = () => new Promise((resolve) => setImmediate(resolve));

beforeEach(async () => {
  mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: 1_000_000 });
  streams = [];
  signedOut = 0;
  globalThis.EventSource = class extends EventTarget {
    constructor() {
      super();
      streams.push(this);
    }
    close() {}
  };
  globalThis.fetch = async () => Response.json({ ticket: 't', expiresAt: Date.now() + 600_000 });
  page.addEventListener('osce:auth:expired', count);
  setStoredAuth({ token: 'bearer', expiresAt: Date.now() + 10_000 });
  unsubscribe = subscribeToChanges(() => {});
  await settle();
  assert.equal(streams.length, 1);
});

afterEach(() => {
  unsubscribe();
  resetChangeStream();
  page.removeEventListener('osce:auth:expired', count);
  clearStoredAuth();
  mock.timers.reset();
});

test('a stream that ends because the sign-in ran out signs the page out, once', async () => {
  mock.timers.tick(10_001);
  streams[0].onerror();
  for (let i = 0; i < 60; i += 1) {
    mock.timers.tick(1000);
    await settle();
  }
  assert.equal(signedOut, 1);
  assert.equal(streams.length, 1);
});

test('a stream that drops while the sign-in stands reconnects and keeps the page', async () => {
  streams[0].onerror();
  mock.timers.tick(1000);
  await settle();
  assert.equal(streams.length, 2);
  assert.equal(signedOut, 0);
});
