// No request of an upload started by one account is ever sent as another: the
// real auth, API client and transports over a fake network, with a second
// account signing in while the first one's upload is still under way.
import assert from 'node:assert/strict';
import { afterEach, beforeEach, test } from 'node:test';
import { readFileSync } from 'node:fs';
import { setTimeout as delay } from 'node:timers/promises';

import * as auth from '../src/auth.js';
import { apiJson } from '../src/lib/apiFetch.js';
import { ITEM_STATUS, planBatch, runBatch } from '../src/lib/batchUpload.js';
import { recordedPartNumbers, uploadParts } from '../src/lib/partUpload.js';
import { uploadFileToResumableSession } from '../src/lib/resumableUpload.js';
import { submitUpload } from '../src/lib/uploadSubmission.js';

const ORIGIN = 'https://osce.example';
const original = { window: globalThis.window, fetch: globalThis.fetch };
const transports = { uploadParts, recordedPartNumbers, uploadFileToResumableSession };
const tracker = Object.fromEntries(['begin', 'reportProgress', 'setPhase', 'note', 'forget', 'fail'].map((name) => [name, () => {}]));
const video = (name = 'v.mp4') => ({ name, type: 'video/mp4', size: 400, slice: () => 'bytes' });
const caseStudy = { name: 'c.pdf', type: 'application/pdf', size: 50, slice: () => ({ arrayBuffer: async () => new TextEncoder().encode('%PDF-1.4').buffer }) };
const limits = { maxVideoBytes: 1e9, maxPdfBytes: 1e9, videoExtensions: ['.mp4'], maxConcurrentUploads: 3, maxBatchSize: 5 };

let sent;
let answers;
let pageListeners;

const json = (body, status = 200) => new Response(JSON.stringify(body), { status });
const plan = (kind, strategy) =>
  strategy === 'gcs_resumable'
    ? { kind, fileId: kind, strategy, partSizeBytes: 100, uploadUrl: `https://bucket.example/${kind}` }
    : { kind, fileId: kind, strategy: 'local_multipart', partSizeBytes: 100, partUrlTemplate: '/api/uploads/u1/parts/{partNumber}' };
const initiated = (strategy) => ({
  uploadId: 'u1',
  session: { id: 's1' },
  fileUploads: [plan('video', strategy), plan('caseStudy', strategy)],
});

// Like the browser's: a request whose signal has fired is never sent, and one
// under way is cut off.
async function network(input, init = {}) {
  const url = String(input);
  if (init.signal?.aborted) throw init.signal.reason;
  const who = new Headers(init.headers).get('Authorization')?.replace('Bearer token-of-', '') ?? 'nobody';
  const call = `${init.method || 'GET'} ${url}`;
  sent.push(`${who}: ${call}`);
  const [, answer] = answers.find(([pattern]) => pattern.test(call)) ?? [null, () => json({})];
  return new Promise((resolve, reject) => {
    init.signal?.addEventListener('abort', () => reject(init.signal.reason), { once: true });
    Promise.resolve(answer()).then(resolve, reject);
  });
}

const signIn = (username, token = `token-of-${username}`) =>
  auth.setStoredAuth({ token, expiresAt: Date.now() + 3_600_000, username, userId: `id-${username}` });
// What the browser code passes; read here so the unfixed modules fail on what they send.
const signal = () => auth.signInSignal?.();
const uploading = (overrides = {}) =>
  submitUpload({
    request: {},
    files: { videos: [video()], caseStudy },
    tracker,
    api: { apiJson },
    transports,
    signal: signal(),
    ...overrides,
  }).catch((error) => error);
const waitFor = async (pattern) => {
  for (let i = 0; i < 300 && !sent.some((line) => pattern.test(line)); i += 1) await delay(2);
  assert.ok(sent.some((line) => pattern.test(line)), `never sent ${pattern}: ${sent.join(' | ')}`);
};
const uploadCallsBy = (who) => sent.filter((line) => line.startsWith(`${who}: `) && /uploads|bucket/.test(line));

beforeEach(() => {
  const storage = new Map();
  sent = [];
  answers = [];
  pageListeners = [];
  globalThis.window = {
    location: { origin: ORIGIN },
    sessionStorage: {
      getItem: (key) => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: (key) => storage.delete(key),
    },
    dispatchEvent: () => {},
    addEventListener: (type, listener) => pageListeners.push([type, listener]),
    fetch: network,
  };
  auth.installFetchAuthShim();
  globalThis.fetch = window.fetch;
  signIn('alice');
});

afterEach(() => {
  auth.clearStoredAuth();
  globalThis.window = original.window;
  globalThis.fetch = original.fetch;
});

const slow = (body = {}) => async () => {
  await delay(30);
  return json(body);
};

test('signing out cuts off a transfer and discards it while the token still works', async () => {
  answers = [[/POST \/api\/uploads\/initiate/, () => json(initiated())], [/PUT/, slow()]];
  const upload = uploading();
  await waitFor(/parts\/3/);
  auth.logout();
  signIn('bob');
  await upload;
  await delay(80);
  assert.deepEqual(uploadCallsBy('bob'), []);
  assert.deepEqual(uploadCallsBy('nobody'), []);
  const alice = sent.filter((line) => /DELETE|logout/.test(line));
  assert.deepEqual(alice, ['alice: DELETE /api/uploads/u1', 'alice: POST /api/auth/logout']);
});

for (const [kind, start] of [
  ['an upload', () => [uploading()]],
  ['a batch', () => [batch(['one.mp4', 'two.mp4', 'three.mp4']).result]],
]) {
  test(`${kind} reserved but not yet answered at the sign-out is discarded when the answer comes`, async () => {
    let reserved = 0;
    answers = [
      [/batches/, () => json({ batchId: 'b1', remaining: 3 })],
      [/initiate/, async () => {
        await delay(60);
        reserved += 1;
        return json({ ...initiated(), uploadId: `u${reserved}`, session: { id: `s${reserved}` } });
      }],
    ];
    const [upload] = start();
    await waitFor(/initiate/);
    await delay(5);
    auth.logout();
    assert.equal(auth.getStoredAuth(), null, 'signed out at once');
    signIn('bob');
    await upload;
    await delay(80);
    assert.deepEqual(uploadCallsBy('bob'), []);
    assert.deepEqual(uploadCallsBy('nobody'), []);
    const discards = Array.from({ length: reserved }, (_, i) => `alice: DELETE /api/uploads/u${i + 1}`);
    assert.ok(reserved > 0);
    assert.deepEqual(sent.slice(-1 - reserved), [...discards, 'alice: POST /api/auth/logout'], 'the token is revoked last');
    assert.equal(auth.getStoredAuth().token, 'token-of-bob');
  });
}

test('an unanswered reservation does not hold the revocation up for long, nor past the page', async (t) => {
  answers = [[/initiate/, () => new Promise(() => {})]];
  const revocations = () => sent.filter((line) => line === 'alice: POST /api/auth/logout').length;
  const settle = async () => { for (let i = 0; i < 50; i += 1) await Promise.resolve(); };
  t.mock.timers.enable({ apis: ['setTimeout'] });
  uploading();
  await settle();
  auth.logout();
  await settle();
  assert.equal(revocations(), 0);
  t.mock.timers.tick(5000);
  await settle();
  assert.equal(revocations(), 1);

  signIn('alice');
  uploading();
  await settle();
  auth.logout();
  await settle();
  assert.equal(revocations(), 1);
  const [type, close] = pageListeners.at(-1);
  assert.equal(type, 'pagehide');
  close();
  await settle();
  assert.equal(revocations(), 2, 'closing the page revokes at once');
});

test('a retry whose backoff outlives the sign-out is not sent as the next account', async () => {
  answers = [[/POST \/api\/uploads\/initiate/, () => json(initiated())], [/PUT/, () => json({}, 503)]];
  const upload = uploading();
  await waitFor(/parts\/3/);
  auth.logout();
  signIn('bob');
  await upload;
  assert.deepEqual(uploadCallsBy('bob'), []);
});

test('an expired session stops the upload and sends nothing more, not even the discard', async () => {
  answers = [
    [/batches/, () => json({ batchId: 'b1', remaining: 3 })],
    [/POST \/api\/uploads\/initiate/, () => json(initiated())],
    [/parts\/1/, () => json({}, 401)],
    [/PUT/, slow()],
  ];
  const { result } = batch(['one.mp4', 'two.mp4', 'three.mp4']);
  await waitFor(/parts\/1/);
  for (let i = 0; i < 100 && auth.getStoredAuth(); i += 1) await Promise.resolve();
  signIn('bob');
  await result;
  await delay(80);
  assert.deepEqual(uploadCallsBy('bob'), []);
  assert.deepEqual(uploadCallsBy('nobody'), []);
});

test('a direct bucket transfer stops too', async () => {
  answers = [[/POST \/api\/uploads\/initiate/, () => json(initiated('gcs_resumable'))], [/bucket/, async () => {
    await delay(30);
    return new Response(null, { status: 308 });
  }]];
  const upload = uploading();
  await waitFor(/bucket/);
  auth.logout();
  signIn('bob');
  await upload;
  await delay(80);
  assert.equal(sent.filter((line) => /bucket/.test(line)).length, 1);
  assert.ok(sent.includes('alice: DELETE /api/uploads/u1'));
  assert.deepEqual(uploadCallsBy('bob'), []);
});

test('an accepted Drive import is left to the server, which finishes it on its own', async () => {
  let polls = 0;
  answers = [
    [/POST \/api\/uploads\/initiate/, () => json(initiated())],
    [/GET \/api\/uploads\/u1/, () => json({ upload: { status: (polls += 1) > 3 ? 'assembling' : 'uploading', files: [] } })],
  ];
  const drive = { ...video(), drive: { fileId: 'd1', getAccessToken: async () => 'google-token' } };
  const upload = uploading({ files: { videos: [drive], caseStudy }, wait: () => delay(20) });
  await waitFor(/GET \/api\/uploads\/u1/);
  auth.logout();
  signIn('bob');
  await upload;
  assert.deepEqual(uploadCallsBy('bob'), []);
  assert.equal(sent.some((line) => /DELETE/.test(line)), false);
});

function batch(names, extra = {}) {
  const controller = new AbortController();
  const uploadSignal = signal();
  uploadSignal?.addEventListener('abort', () => controller.abort(), { once: true });
  const finished = [];
  const result = runBatch({
    items: planBatch(names.map((name, i) => ({ ...video(name), lastModified: i })), limits).items,
    caseStudy,
    request: {},
    limits,
    submitUpload,
    api: { apiJson },
    tracker,
    transports,
    signal: controller.signal,
    uploadSignal,
    onItemFinished: (item) => finished.push(item.id),
    ...extra,
  });
  return { result, finished };
}

test('a lone recording waiting for an upload slot is not initiated as the next account', async () => {
  answers = [[/initiate/, () => json({ error: 'You have 3 uploads in flight.' }, 429)]];
  const { result } = batch(['one.mp4'], { retry: { maxAttempts: 12, baseMs: 40, maxMs: 40 } });
  await waitFor(/initiate/);
  auth.logout();
  signIn('bob');
  answers = [[/initiate/, () => json(initiated())]];
  const { items } = await result;
  await delay(80);
  assert.deepEqual(uploadCallsBy('bob'), []);
  assert.equal(items[0].status, ITEM_STATUS.SKIPPED);
});

test('a batch stops with its sign-in: nothing started, resumed or cleaned up as the next account', async () => {
  let uploads = 0;
  answers = [
    [/batches/, () => json({ batchId: 'b1', remaining: 3 })],
    [/initiate/, () => {
      uploads += 1;
      return json({ ...initiated(), uploadId: `u${uploads}`, session: { id: `s${uploads}` } });
    }],
    [/PUT/, slow()],
  ];
  const { result, finished } = batch(['one.mp4', 'two.mp4', 'three.mp4']);
  await waitFor(/parts\/3/);
  auth.logout();
  signIn('bob');
  await result;
  await delay(80);
  assert.deepEqual(uploadCallsBy('bob'), []);
  assert.deepEqual(uploadCallsBy('nobody'), []);
  assert.deepEqual(sent.filter((line) => /DELETE/.test(line)).sort(), ['alice: DELETE /api/uploads/u1', 'alice: DELETE /api/uploads/u2']);
  assert.deepEqual(finished, []);
});

test('the same account can sign straight back in and upload again', async () => {
  answers = [[/POST \/api\/uploads\/initiate/, () => json(initiated())], [/PUT/, slow()]];
  const first = uploading();
  await waitFor(/parts\/3/);
  auth.logout();
  signIn('alice');
  assert.equal((await first) instanceof Error, true);
  sent = [];
  assert.equal((await uploading()).uploadId, 'u1');
  sent = [];
  auth.logout();
  assert.deepEqual(sent, ['alice: POST /api/auth/logout'], 'a finished upload has nothing to discard');
});

test('a password change mid-upload keeps the upload going on the fresh token', async () => {
  let current = 'token-of-alice';
  answers = [
    [/POST \/api\/uploads\/initiate/, () => json(initiated())],
    [/POST \/api\/auth\/password/, () => {
      current = 'token-of-alice-again';
      return json({ token: current, expiresAt: Date.now() + 3_600_000, username: 'alice', userId: 'id-alice' });
    }],
  ];
  // A part stamped with the old token and still queued when the new one arrives is refused.
  const refusing = network;
  let held = [];
  window.fetch = async (input, init) => {
    if (!/parts\/[23]$/.test(String(input)) || held === null) return refusing(input, init);
    await new Promise((resolve) => held.push(resolve));
    const stale = new Headers(init.headers).get('Authorization') !== `Bearer ${current}`;
    return stale ? json({ error: 'Authentication required.' }, 401) : refusing(input, init);
  };
  window.__osceFetchPatched = false;
  auth.installFetchAuthShim();
  globalThis.fetch = window.fetch;

  const upload = uploading();
  await waitFor(/parts\/1/);
  await auth.changePasswordRequest('old', 'new');
  const waiting = held;
  held = null;
  waiting.forEach((release) => release());
  assert.equal((await upload).uploadId, 'u1');
});

const minted = (username, token = `token-of-${username}`) => json({ token, expiresAt: Date.now() + 3_600_000, username, userId: `id-${username}` });
const held = () => {
  let release;
  const answer = new Promise((resolve) => { release = resolve; });
  return [() => answer, release];
};

for (const next of [null, 'bob', 'alice']) {
  test(`a password answered after the sign-out is not the sign-in of ${next ?? 'an empty tab'}`, async () => {
    const [answer, release] = held();
    answers = [[/auth\/password/, answer]];
    const change = auth.changePasswordRequest('old', 'new').then(() => 'told it worked', (error) => error);
    auth.logout();
    if (next) signIn(next, `token-of-${next}-now`);
    release(minted('alice', 'token-of-alice-late'));
    const outcome = await change;
    await delay(5);
    assert.equal(auth.getStoredAuth()?.token, next ? `token-of-${next}-now` : undefined);
    assert.equal(outcome.kind, 'abort', 'the caller must not take it for a sign-in');
    assert.deepEqual(sent, [
      'alice: POST /api/auth/password',
      'alice: POST /api/auth/logout',
      'alice-late: POST /api/auth/logout',
    ]);
  });
}

test('a sign-in answered after a later one was asked for is dropped', async () => {
  auth.clearStoredAuth();
  const [first, answerAlice] = held();
  const queue = [first, () => minted('bob')];
  answers = [[/auth\/login/, () => queue.shift()()]];
  const alice = auth.loginRequest('alice', 'pw').then(() => 'told it worked', (error) => error);
  await auth.loginRequest('bob', 'pw');
  answerAlice(minted('alice'));
  assert.equal((await alice).kind, 'abort');
  await delay(5);
  assert.equal(auth.getStoredAuth().username, 'bob');
  assert.ok(sent.includes('alice: POST /api/auth/logout'));
});

const refusedOnce = () => {
  let refused = false;
  return () => {
    if (refused) return json({});
    refused = true;
    return json({ error: 'Authentication required.' }, 401);
  };
};
const settledWithin = (work, ms) => Promise.race([work, delay(ms, 'still waiting')]);

test('a refusal that overtakes the password answer waits for it', async () => {
  const [answer, release] = held();
  answers = [[/auth\/password/, answer], [/POST \/api\/uploads\/initiate/, () => json(initiated())], [/parts\/2/, refusedOnce()]];
  const change = auth.changePasswordRequest('old', 'new');
  const upload = uploading();
  await waitFor(/parts\/2/);
  await delay(20);
  release(minted('alice', 'token-of-alice-new'));
  await change;
  assert.equal((await upload).uploadId, 'u1');
  assert.ok(sent.includes('alice-new: PUT /api/uploads/u1/parts/2'));
});

for (const [kind, respond] of [
  ['refused', () => json({ error: 'The current password is not right.' }, 400)],
  ['itself refused for its token', () => json({ error: 'Authentication required.' }, 401)],
  ['cut off', () => { throw new TypeError('Failed to fetch'); }],
]) {
  test(`a refusal during a password change that is ${kind} expires the session`, async () => {
    const [answer, release] = held();
    answers = [[/auth\/password/, () => answer().then(respond)], [/GET/, refusedOnce()]];
    const change = auth.changePasswordRequest('old', 'new').catch((error) => error);
    const refusal = window.fetch('/api/sessions');
    await delay(5);
    assert.ok(auth.getStoredAuth(), 'not judged before the answer');
    release();
    assert.equal((await settledWithin(refusal, 200)).status, 401);
    await settledWithin(change, 200);
    assert.equal(auth.getStoredAuth(), null);
    assert.equal(sent.filter((line) => /GET/.test(line)).length, 1);
  });
}

test('a password change that never answers holds a refusal for a bounded time', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const spin = async () => { for (let i = 0; i < 50; i += 1) await Promise.resolve(); };
  answers = [[/auth\/password/, () => new Promise(() => {})], [/GET/, refusedOnce()]];
  auth.changePasswordRequest('old', 'new');
  let status;
  window.fetch('/api/sessions').then((response) => { status = response.status; });
  await spin();
  assert.equal(status, undefined);
  t.mock.timers.tick(5000);
  await spin();
  assert.equal(status, 401);
  assert.equal(auth.getStoredAuth(), null);
});

test('a refusal waiting for a password change is let go by the sign-out and touches nothing', async () => {
  answers = [[/auth\/password/, () => new Promise(() => {})], [/GET/, refusedOnce()]];
  auth.changePasswordRequest('old', 'new');
  const refusal = window.fetch('/api/sessions');
  await delay(5);
  auth.logout();
  signIn('alice', 'token-of-alice-now');
  assert.equal((await settledWithin(refusal, 200)).status, 401);
  assert.equal(auth.getStoredAuth().token, 'token-of-alice-now');
  assert.equal(sent.filter((line) => /GET/.test(line)).length, 1);
});

test('the dashboard and the batch hand their uploads the sign-in they started under', () => {
  const read = (path) => readFileSync(new URL(path, import.meta.url), 'utf8');
  assert.match(read('../src/OSCEAiMarkerMockup.jsx'), /submitUpload\(\{\s*signal: signInSignal\(\),/);
  const hook = read('../src/lib/useBatchUpload.js');
  assert.match(hook, /const uploadSignal = signInSignal\(\);/);
  assert.match(hook, /uploadSignal\.addEventListener\('abort', \(\) => controller\.abort\(\)/);
  assert.match(hook, /^\s*uploadSignal,$/m);
});
