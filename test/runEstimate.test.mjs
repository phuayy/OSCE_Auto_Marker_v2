// Finish estimates for in-flight sessions (src/lib/runEstimate.js).
import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  estimateAllFinished,
  estimateRemaining,
  formatEstimate,
  stepRemainingSeconds,
  typicalStepSeconds,
} from '../src/lib/runEstimate.js';

const NOW = Date.parse('2027-01-02T10:00:00Z');
const ago = (seconds) => new Date(NOW - seconds * 1000).toISOString();

const TYPICAL = {
  audio_extraction: { seconds: 10, secondsPerMinute: 1, samples: 5 },
  transcription: { seconds: 300, secondsPerMinute: 30, samples: 5 },
  transcript_normalization: { seconds: 2, secondsPerMinute: null, samples: 5 },
  llm_preprocess: { seconds: 0, secondsPerMinute: null, samples: 5 },
  audio_professionalism: { seconds: 20, secondsPerMinute: null, samples: 5 },
  communication_scoring: { seconds: 200, secondsPerMinute: null, samples: 5 },
  content_scoring: { seconds: 400, secondsPerMinute: null, samples: 5 },
  assessment_persistence: { seconds: 1, secondsPerMinute: null, samples: 5 },
  person_detection: { seconds: 900, secondsPerMinute: 10, samples: 3 },
};
const MODEL = { typical: TYPICAL, workerSlots: 2, gpuSlots: 1 };

test('the rough wording: seconds, minutes, then half hours, always rounded up', () => {
  assert.equal(formatEstimate(3), 'about 5 s');
  assert.equal(formatEstimate(42), 'about 45 s');
  assert.equal(formatEstimate(61), 'within 2 min');
  assert.equal(formatEstimate(9 * 60), 'within 9 min');
  assert.equal(formatEstimate(11 * 60), 'within 15 min');
  assert.equal(formatEstimate(29 * 60), 'within 30 min');
  assert.equal(formatEstimate(31 * 60), 'within 1 h');
  assert.equal(formatEstimate(61 * 60), 'within 1 h 30 min');
  assert.equal(formatEstimate(115 * 60), 'within 2 h');
  assert.equal(formatEstimate(null), '');
});

test('a duration-scaled step follows the recording, others the plain median', () => {
  assert.equal(typicalStepSeconds(TYPICAL, 'transcription', 1200), 600);
  assert.equal(typicalStepSeconds(TYPICAL, 'transcription', null), 300);
  assert.equal(typicalStepSeconds(TYPICAL, 'content_scoring', 1200), 400);
  assert.equal(typicalStepSeconds(TYPICAL, 'toString', null), null);
  assert.equal(typicalStepSeconds(null, 'transcription'), null);
});

test('a running step blends its own pace with the usual length, by how far it is', () => {
  // Halfway after 100 s: its pace says 100 s more; the usual 300 s says 150.
  const left = stepRemainingSeconds({ status: 'running', progress: 50, startedAt: ago(100) }, 300, NOW);
  assert.equal(left, 0.5 * 100 + 0.5 * 150);
  // Too early to extrapolate: the usual length, less the time spent.
  assert.equal(stepRemainingSeconds({ status: 'running', progress: 1, startedAt: ago(100) }, 300, NOW), 200);
  // Overran its usual length: still a little more, never none.
  assert.equal(stepRemainingSeconds({ status: 'running', startedAt: ago(900) }, 300, NOW), 30);
  assert.equal(stepRemainingSeconds({ status: 'completed' }, 300, NOW), 0);
  assert.equal(stepRemainingSeconds(undefined, 300, NOW), 300);
  assert.equal(stepRemainingSeconds(undefined, null, NOW), null);
});

test('a standard run counts the steps left, the two scoring branches side by side', () => {
  const entry = {
    status: 'processing',
    workflow: 'standard',
    steps: {
      audio_extraction: { status: 'completed' },
      whisperx: { status: 'completed' },
      transcript_normalization: { status: 'completed' },
      llm_preprocess: { status: 'skipped' },
      audio_professionalism: { status: 'completed' },
      communication_scoring: { status: 'running', startedAt: ago(50) },
      content_scoring: { status: 'running', startedAt: ago(50) },
    },
  };
  const estimate = estimateRemaining(entry, MODEL, NOW);
  // max(communication 150, content 350) + saving 1.
  assert.equal(estimate.seconds, 351);
  assert.equal(estimate.basis, 'history');
});

test('a queued run is its whole usual length; a long one only its split', () => {
  const queued = estimateRemaining({ status: 'queued', workflow: 'standard', media: { durationSeconds: 600 } }, MODEL, NOW);
  assert.equal(queued.seconds, 10 + 300 + 2 + 0 + Math.max(220, 400) + 1);
  assert.equal(queued.gpuSeconds, 300);
  const long = estimateRemaining({ status: 'queued', workflow: 'long', media: { durationSeconds: 3600 } }, MODEL, NOW);
  assert.equal(long.seconds, 600);
});

test('no history: the gauge extrapolated from the run time, else nothing', () => {
  const entry = {
    status: 'processing',
    workflow: 'standard',
    pipelineStartedAt: ago(600),
    steps: { audio_extraction: { status: 'completed' }, transcription: { status: 'completed' }, transcript_normalization: { status: 'completed' } },
  };
  const estimate = estimateRemaining(entry, { typical: {} }, NOW);
  assert.equal(estimate.basis, 'progress');
  // 3 of 9 slices done in 600 s: 1200 s more.
  assert.ok(Math.abs(estimate.seconds - 1200) < 1e-6);
  assert.equal(estimateRemaining({ status: 'queued' }, { typical: {} }, NOW), null);
  assert.equal(estimateRemaining({ status: 'completed' }, MODEL, NOW), null);
});

test('the total places runs on the worker slots, running first, then the queue', () => {
  const run = () => ({ status: 'processing', workflow: 'long', currentStep: 'person_detection', steps: { person_detection: { status: 'running', startedAt: ago(0) } } });
  const model = { typical: { person_detection: { seconds: 600, secondsPerMinute: null } }, workerSlots: 2, gpuSlots: 0 };
  const queued = { status: 'queued', workflow: 'long' };
  // Two running (600 each) on two slots, two queued after them: 1200.
  const total = estimateAllFinished([{ ...run(), id: 'a' }, { ...run(), id: 'b' }, { ...queued, id: 'c' }, { ...queued, id: 'd' }], model, NOW);
  assert.equal(total.seconds, 1200);
  // A queued run's finish counts its wait for a slot.
  assert.equal(total.finishes.get('a'), 600);
  assert.equal(total.finishes.get('c'), 1200);
  assert.equal(total.counted, 4);
  assert.equal(total.unknown, 0);
});

test('the accelerator bounds the total however many slots there are', () => {
  const model = { typical: { person_detection: { seconds: 600, secondsPerMinute: null } }, workerSlots: 4, gpuSlots: 1 };
  const queued = { status: 'queued', workflow: 'long' };
  assert.equal(estimateAllFinished([queued, queued, queued], model, NOW).seconds, 1800);
});

test('a run with nothing to go on is counted as unknown, not as zero', () => {
  const total = estimateAllFinished([{ status: 'queued' }], { typical: {}, workerSlots: 1 }, NOW);
  assert.equal(total.seconds, null);
  assert.equal(total.unknown, 1);
  assert.equal(estimateAllFinished([], MODEL, NOW).seconds, null);
});
