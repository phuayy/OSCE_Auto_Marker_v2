// The timeline editor says when person detection failed and the split came from
// bell sounds instead, and only then.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { runnerImport } from 'vite';

const src = fileURLToPath(new URL('../src', import.meta.url));
const { module } = await runnerImport(`${src}/workspace/ManualTimelineEditor.jsx`, { resolve: { alias: { '@': src } } });

const NOTICE =
  /role="note"[^>]*>Person detection did not work on this recording, so it was split by bell sounds\. Check the boundaries\.</;

function shows(...bellFallback) {
  const videoClips = bellFallback.map((flag, index) => ({ id: `c${index}`, start: index, end: index + 1, bellFallback: flag }));
  const session = { id: 's1', outputs: { videoClips: bellFallback.length ? videoClips : null } };
  return NOTICE.test(
    renderToStaticMarkup(
      createElement(module.default, {
        session, manualBoundaries: [], manualLabels: ['Student 1'], manualSegmentKinds: [], videoDurationSeconds: 60, currentVideoTime: 0,
      }),
    ),
  );
}

test('a clip list that bell sounds stood in for says so', () => {
  assert.equal(shows(true, true), true);
  assert.equal(shows(false, true), true);
});

test('no notice for any other clip list, or none', () => {
  assert.equal(shows(false, false), false);
  assert.equal(shows(undefined), false);
  assert.equal(shows(), false);
});
