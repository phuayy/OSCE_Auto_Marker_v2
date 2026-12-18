// What the join panel's drop zone does with a drag, against the real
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
const { module } = await runnerImport(`${src}/components/upload/JoinedRecordingsPanel.jsx`, { resolve: { alias: { '@': src } } });
const { JoinedRecordingsPanel } = module;

const inside = {};
function drag(types, extra = {}) {
  return {
    dataTransfer: { types, files: [] },
    currentTarget: { contains: (node) => node === inside },
    preventDefault() {},
    ...extra,
  };
}

/** Fire `[handler, event]` pairs at the drop zone; whether it ends highlighted. */
function litAfter(events) {
  const joined = { items: [], infos: {}, rejected: [], summary: {}, differences: '', limits: null, addFiles() {} };
  let fired = false;
  function Probe() {
    const panel = JoinedRecordingsPanel({ joined });
    if (!fired) {
      fired = true;
      const zone = panel.props.children.find((child) => child?.props?.onDragOver);
      for (const [handler, event] of events) zone.props[handler](event);
    }
    return panel;
  }
  return renderToStaticMarkup(createElement(Probe)).includes(' border-cyan-500 ');
}

const over = ['onDragOver', drag(['Files'])];

test('a drag of files lights the zone; a card being sorted does not', () => {
  assert.equal(litAfter([over]), true);
  assert.equal(litAfter([['onDragOver', drag(['text/plain'])]]), false);
});

test('moving onto the icon, text or button inside keeps the highlight; leaving the zone clears it', () => {
  assert.equal(litAfter([over, ['onDragLeave', drag(['Files'], { relatedTarget: inside })]]), true);
  assert.equal(litAfter([over, ['onDragLeave', drag(['Files'], { relatedTarget: null })]]), false);
});
