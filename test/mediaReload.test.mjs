// Run with: npm run test:ui
import assert from 'node:assert/strict';
import test from 'node:test';

import { isTicketedMediaUrl, resumePoint, shouldReloadWithNewTicket } from '../src/lib/mediaReload.js';

// What Chrome reported in the reproduction: a seek after the stream ticket in
// the player's URL had lapsed, answered 401 by /media/.
const LAPSED_TICKET_SEEK = { code: 2, message: 'PipelineStatus::PIPELINE_ERROR_READ: FFmpegDemuxer: data source error' };
// ...and a first load the server refused.
const REFUSED_LOAD = { code: 4, message: 'MEDIA_ELEMENT_ERROR: Format error' };

test('only server /media/ URLs carry a ticket', () => {
  assert.equal(isTicketedMediaUrl('/media/source/sessions/s1/video.mp4?ticket=x'), true);
  assert.equal(isTicketedMediaUrl('blob:http://localhost/abc'), false);
  assert.equal(isTicketedMediaUrl('https://storage.googleapis.com/bucket/v.mp4?X-Goog-Signature=1'), false);
  assert.equal(isTicketedMediaUrl(null), false);
});

test('a refused /media/ request earns one reload with a new ticket', () => {
  const url = '/media/source/sessions/s1/video.mp4?ticket=old';
  assert.equal(shouldReloadWithNewTicket(url, LAPSED_TICKET_SEEK), true);
  assert.equal(shouldReloadWithNewTicket(url, REFUSED_LOAD), true);
  assert.equal(shouldReloadWithNewTicket(url, LAPSED_TICKET_SEEK, { retried: true }), false);
});

test('a format the browser cannot decode is not retried, nor is anything off /media/', () => {
  assert.equal(shouldReloadWithNewTicket('/media/x.mp4', { code: 3, message: 'PIPELINE_ERROR_DECODE' }), false);
  assert.equal(shouldReloadWithNewTicket('/media/x.mp4', { code: 4, message: 'DEMUXER_ERROR_NO_SUPPORTED_STREAMS' }), false);
  assert.equal(shouldReloadWithNewTicket('/media/x.mp4', { code: 1, message: '' }), false);
  assert.equal(shouldReloadWithNewTicket('blob:http://localhost/abc', REFUSED_LOAD), false);
});

test('the reload resumes at the position the viewer had reached, playing if it was', () => {
  assert.deepEqual(resumePoint({ currentTime: 110, paused: false }), { time: 110, playing: true });
  assert.deepEqual(resumePoint({ currentTime: 42.5, paused: true }), { time: 42.5, playing: false });
  assert.deepEqual(resumePoint({ currentTime: Number.NaN, paused: true }), { time: 0, playing: false });
  assert.deepEqual(resumePoint(null), { time: 0, playing: false });
});
