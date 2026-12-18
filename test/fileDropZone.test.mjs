// What the shared upload drop zone does with a drag, against the real
// component. There is no DOM here: React's server renderer applies state set
// while a component renders, so firing the handlers during the first pass and
// reading the final markup shows what the zone looks like afterwards.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

const src = fileURLToPath(new URL('../src', import.meta.url));
const { module } = await runnerImport(`${src}/components/upload/FileDropZone.jsx`, { resolve: { alias: { '@': src } } });
const { FileDropZone } = module;

const inside = {};
function drag(types, files = []) {
  const event = {
    dataTransfer: { types, files },
    currentTarget: { contains: (node) => node === inside },
    accepted: false,
    preventDefault: () => {
      event.accepted = true;
    },
  };
  return event;
}

/** Fire `[handler, event]` pairs at the zone; whether it ends highlighted. */
function litAfter(events, props = {}) {
  let fired = false;
  function Probe() {
    const zone = FileDropZone({ label: 'Choose a file', onPick() {}, onFiles() {}, ...props });
    if (!fired) {
      fired = true;
      for (const [handler, event] of events) zone.props[handler](event);
    }
    return zone;
  }
  return renderToStaticMarkup(createElement(Probe)).includes(' border-cyan-500 ');
}

test('a drag of files lights the zone and is accepted', () => {
  const over = drag(['Files']);
  assert.equal(litAfter([['onDragOver', over]]), true);
  assert.equal(over.accepted, true);
});

test('a drag that carries no file (a card being sorted) neither lights the zone nor is accepted', () => {
  const over = drag(['text/plain']);
  assert.equal(litAfter([['onDragOver', over]]), false);
  assert.equal(over.accepted, false);
});

test('moving onto the icon or text inside keeps the highlight; leaving the zone clears it', () => {
  const over = ['onDragOver', drag(['Files'])];
  assert.equal(litAfter([over, ['onDragLeave', { ...drag(['Files']), relatedTarget: inside }]]), true);
  assert.equal(litAfter([over, ['onDragLeave', { ...drag(['Files']), relatedTarget: null }]]), false);
});

test('a drop hands over the files; a disabled zone takes the drop and ignores it', () => {
  const file = { name: 'station.mp4' };
  const received = [];
  const onFiles = (files) => received.push(files);
  assert.equal(litAfter([['onDragOver', drag(['Files'])], ['onDrop', drag(['Files'], [file])]], { onFiles }), false);
  assert.deepEqual(received, [[file]]);

  const refused = drag(['Files'], [file]);
  litAfter([['onDrop', refused]], { onFiles, disabled: true });
  assert.equal(refused.accepted, true);
  assert.equal(received.length, 1);
});
