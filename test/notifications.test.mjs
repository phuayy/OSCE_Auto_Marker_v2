// The notification hook against answers that arrive late: an older poll, a
// dismiss, and the previous user's requests after a sign-out. The real hook
// runs under react-dom; the probe renders nothing, so its container is a stub.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { act, createElement } from 'react';
import { runnerImport } from 'vite';

globalThis.window = globalThis;
globalThis.HTMLIFrameElement = class {};
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const { createRoot } = await import('react-dom/client');

const src = fileURLToPath(new URL('../src', import.meta.url));
const { module } = await runnerImport(`${src}/notifications.jsx`, {
  resolve: { alias: { '@': src } },
  plugins: [
    {
      name: 'fake-change-stream',
      enforce: 'pre',
      resolveId: (id) => (/[/]changeStream$/.test(id) ? '\0fake-change-stream' : null),
      load: (id) =>
        id === '\0fake-change-stream' ? 'export const useChangeStream = (handler) => { globalThis.emitChange = handler; };' : null,
    },
  ],
});

const note = (id, read) => ({ id, title: `Note ${id}`, body: '', createdAt: '2026-12-01T00:00:00Z', read });
const feed = (...items) => ({ notifications: items, unreadCount: items.filter((item) => !item.read).length });

/** The hook, mounted signed in, with every request held until the test answers it. */
async function mount(t) {
  const pending = [];
  globalThis.fetch = (url, init) =>
    new Promise((resolve) => {
      pending.push({
        key: `${init.method || 'GET'} ${url}`,
        answer: (body, status = 200) => act(async () => resolve({ ok: status < 400, status, headers: new Headers(), json: async () => body })),
      });
    });
  const hook = {};
  function Probe({ enabled }) {
    Object.assign(hook, module.useNotifications(enabled));
    return null;
  }
  const document = { nodeType: 9, addEventListener() {}, defaultView: null };
  const root = createRoot({ nodeType: 1, tagName: 'DIV', addEventListener() {}, removeEventListener() {}, ownerDocument: document });
  const setSignedIn = (enabled) => act(async () => root.render(createElement(Probe, { enabled })));
  t.after(() => act(async () => root.unmount()));
  await setSignedIn(true);
  return {
    hook,
    pending,
    setSignedIn,
    change: () => act(async () => globalThis.emitChange({ type: 'change', table: 'notifications' })),
    push: (notification) => act(async () => globalThis.emitChange({ type: 'notification', notification })),
    unreadIds: () => hook.items.filter((item) => !item.read).map((item) => item.id),
  };
}

test('an older poll answering last does not turn a read notification unread again', async (t) => {
  const { hook, pending, change, unreadIds } = await mount(t);
  await change();
  const [older, newer] = pending;
  await newer.answer(feed(note('1', true)));
  await older.answer(feed(note('1', false)));
  assert.deepEqual(unreadIds(), []);
  assert.equal(hook.unreadCount, 0);
  assert.equal(hook.toast, null);
});

test('a failed newer poll neither ends the wait nor costs the older answer', async (t) => {
  const { hook, pending, change, unreadIds } = await mount(t);
  await change();
  const [older, newer] = pending;
  await newer.answer({ detail: 'no' }, 404);
  assert.equal(hook.hasLoaded, false, 'the other poll is still out');
  await older.answer(feed(note('1', false)));
  assert.deepEqual([hook.hasLoaded, hook.unreadCount, unreadIds()], [true, 1, ['1']]);
});

test('an older answer that lands while a newer poll is out is shown', async (t) => {
  const { hook, pending, change } = await mount(t);
  await change();
  const [older, newer] = pending;
  await older.answer(feed(note('1', false)));
  assert.deepEqual([hook.hasLoaded, hook.unreadCount], [true, 1]);
  await newer.answer({ detail: 'no' }, 404);
  assert.deepEqual([hook.hasLoaded, hook.unreadCount], [true, 1]);
});

test('the wait ends when every poll out has failed', async (t) => {
  const { hook, pending, change } = await mount(t);
  await change();
  await pending[0].answer({ detail: 'no' }, 404);
  assert.equal(hook.hasLoaded, false);
  await pending[1].answer({ detail: 'no' }, 404);
  assert.equal(hook.hasLoaded, true);
});

test('a poll sent before a dismiss does not undo it, and what that poll carried still arrives', async (t) => {
  const { hook, pending, change, unreadIds } = await mount(t);
  await pending[0].answer(feed(note('1', false)));
  await change();
  await act(async () => void hook.dismiss('1'));
  const [, poll, read] = pending;
  assert.equal(read.key, 'POST /api/notifications/1/read');
  await poll.answer(feed(note('2', false), note('1', false)));
  assert.deepEqual(unreadIds(), [], 'the poll predates the dismiss');
  await read.answer({ unreadCount: 1 });
  await pending[3].answer(feed(note('2', false), note('1', true)));
  assert.deepEqual(unreadIds(), ['2']);
  assert.equal(hook.unreadCount, 1);
  assert.equal(hook.toast.id, '2');
});

test('of two quick dismisses the first answer does not restore the badge', async (t) => {
  const { hook, pending } = await mount(t);
  await pending[0].answer(feed(note('2', false), note('1', false)));
  await act(async () => void hook.dismiss('1'));
  await act(async () => void hook.dismiss('2'));
  assert.equal(hook.unreadCount, 0);
  await pending[1].answer({ unreadCount: 1 });
  assert.equal(hook.unreadCount, 0);
  await pending[2].answer({ unreadCount: 0 });
  await pending[3].answer(feed(note('2', true), note('1', true)));
  assert.equal(hook.unreadCount, 0);
});

test('a slow dismiss is re-read once it is stored, whichever answers last', async (t) => {
  const { hook, pending, unreadIds } = await mount(t);
  await pending[0].answer(feed(note('2', false), note('1', false)));
  await act(async () => void hook.dismiss('1'));
  await act(async () => void hook.dismiss('2'));
  await pending[2].answer({ unreadCount: 1 });
  assert.equal(pending.length, 3, 'the server may still say 1 is unread');
  await pending[1].answer({ unreadCount: 0 });
  await pending[3].answer(feed(note('2', true), note('1', true)));
  assert.deepEqual([hook.unreadCount, unreadIds()], [0, []]);
});

test('a dismiss stored after a quick sign-out and sign-in is re-read', async (t) => {
  const { hook, pending, setSignedIn, unreadIds } = await mount(t);
  await pending[0].answer(feed(note('1', false)));
  await act(async () => void hook.dismiss('1'));
  await setSignedIn(false);
  await setSignedIn(true);
  await pending[2].answer(feed(note('1', false)));
  await pending[1].answer({ unreadCount: 0 });
  await pending[3].answer(feed(note('1', true)));
  assert.deepEqual([hook.unreadCount, unreadIds()], [0, []]);
});

test('a poll the server read before the dismiss was stored is corrected when the dismiss is', async (t) => {
  const { hook, pending, change, unreadIds } = await mount(t);
  await pending[0].answer(feed(note('1', false)));
  await act(async () => void hook.dismiss('1'));
  await change();
  await pending[2].answer(feed(note('1', false)));
  await pending[1].answer({ unreadCount: 0 });
  await pending[3].answer(feed(note('1', true)));
  assert.deepEqual(unreadIds(), []);
});

test('a dismiss before the first poll lands does not leave the feed loading', async (t) => {
  const { hook, pending, push, unreadIds } = await mount(t);
  await push(note('1', false));
  await act(async () => void hook.dismiss('1'));
  await pending[0].answer(feed(note('1', false)));
  await pending[1].answer({ unreadCount: 0 });
  await pending[2].answer(feed(note('1', true)));
  assert.equal(hook.hasLoaded, true);
  assert.deepEqual(unreadIds(), []);
});

for (const [name, start, answer] of [
  ['poll', ({ change }) => change(), feed(note('a', false))],
  ['dismiss', ({ hook }) => act(async () => void hook.dismiss('a')), { unreadCount: 7 }],
  ['dismiss all', ({ hook }) => act(async () => void hook.dismissAll()), { unreadCount: 7 }],
]) {
  test(`after a sign-out the previous user's ${name} answer is dropped, before and after the next sign-in`, async (t) => {
    for (const landsBeforeSignIn of [true, false]) {
      const probe = await mount(t);
      const { hook, pending, setSignedIn } = probe;
      await pending[0].answer(feed(note('a', false)));
      await start(probe);
      const late = pending[1];
      await setSignedIn(false);
      if (landsBeforeSignIn) await late.answer(answer);
      assert.deepEqual([hook.items, hook.unreadCount, hook.toast, hook.hasLoaded], [[], 0, null, false]);
      await setSignedIn(true);
      await pending[2].answer(feed(note('b', false)));
      if (!landsBeforeSignIn) await late.answer(answer);
      assert.deepEqual(hook.items.map((item) => item.id), ['b']);
      assert.equal(hook.unreadCount, 1);
      assert.equal(hook.toast, null, 'the first load of a sign-in raises no toast');
      // The dismiss may be this account's own, stored after that first load.
      const reread = !landsBeforeSignIn && name !== 'poll';
      assert.equal(pending.length, reread ? 4 : 3);
    }
  });
}

test('a refused dismiss-all still re-reads the server', async (t) => {
  const { hook, pending } = await mount(t);
  await pending[0].answer(feed(note('1', false)));
  await act(async () => void hook.dismissAll());
  await pending[1].answer({ detail: 'no' }, 400);
  await pending[2].answer(feed(note('1', false)));
  assert.equal(hook.unreadCount, 1);
});
