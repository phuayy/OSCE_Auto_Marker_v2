import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import { describeMediaState } from '../src/lib/videoMedia.js';

// GET /api/sessions/{id} answers {session}. Handing the wrapper to the media
// rules reads as a list row with no media, so a ready copy showed an empty
// black frame with no message.
const readySession = {
  files: {
    video: {
      url: '/media/source/x.mp4',
      playback: { url: '/media/playback/x/x-playback.mp4' },
      poster: { url: '/media/playback/x/x-poster.jpg' },
      media: { status: 'ready', browserPlayable: false },
    },
  },
};

test('the session document, not its response wrapper, is what can be watched', () => {
  assert.equal(describeMediaState(readySession).canWatch, true);
  assert.equal(describeMediaState({ session: readySession }).canWatch, false);
});

test('the Watch dialog unwraps the session response before reading it', () => {
  const source = readFileSync(new URL('../src/components/video/WatchVideoDialog.jsx', import.meta.url), 'utf8');
  assert.match(source, /setSession\(body\?\.session \?\? null\)/);
});
