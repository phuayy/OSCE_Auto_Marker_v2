// Unit tests for the session-card stage gauge.
//
// Run with: npm run test:ui  (node --test, no test framework dependency)
import assert from 'node:assert/strict';
import { test } from 'node:test';

import {
  IN_FLIGHT_STATUSES,
  canonicalStepId,
  PIPELINE_STAGE_SEQUENCE,
  describeProcessingStage,
  formatProcessingStageLabel,
} from '../src/lib/processingStage.js';

const SLICES = PIPELINE_STAGE_SEQUENCE.length + 1;
const TRANSCRIPTION_INDEX = PIPELINE_STAGE_SEQUENCE.findIndex(([step]) => step === 'transcription');

// A processing run starts where `queued` leaves off (0.15, just above it) and
// places its step credits on the rest of the bar.
const PROCESSING_FLOOR = 0.15;
function pipelineFraction(credits) {
  return PROCESSING_FLOOR + (1 - PROCESSING_FLOOR) * (credits / SLICES);
}

function assertClose(actual, expected, message) {
  assert.ok(Math.abs(actual - expected) < 1e-9, `${message || ''} expected ${expected}, got ${actual}`);
}

function processing(fields = {}) {
  return { status: 'processing', workflow: 'standard', ...fields };
}

test('a terminal session has no stage to show', () => {
  assert.equal(describeProcessingStage({ status: 'completed' }), null);
  assert.equal(describeProcessingStage({ status: 'failed' }), null);
  assert.equal(describeProcessingStage(null), null);
});

test('pre-pipeline statuses keep their fixed fractions', () => {
  assert.deepEqual(describeProcessingStage({ status: 'assembling' }), {
    label: 'Assembling upload',
    fraction: 0.05,
    stepPercent: null,
  });
  assert.deepEqual(describeProcessingStage({ status: 'queued' }), {
    label: 'Queued for processing',
    fraction: 0.1,
    stepPercent: null,
  });
});

test('every in-flight status yields a stage', () => {
  for (const status of IN_FLIGHT_STATUSES) {
    assert.notEqual(describeProcessingStage(processing({ status, currentStep: 'transcription' })), null);
  }
});

test('a step without a reading sits at its own start until it reports', () => {
  const stage = describeProcessingStage(processing({ currentStep: 'transcription' }));

  assert.equal(stage.label, 'Transcribing speech');
  assert.equal(stage.stepPercent, null);
  assertClose(stage.fraction, pipelineFraction(TRANSCRIPTION_INDEX));
});

test('a streamed reading moves the bar inside the step slice', () => {
  const start = describeProcessingStage(processing({ currentStep: 'transcription', stepProgress: 0 }));
  const middle = describeProcessingStage(processing({ currentStep: 'transcription', stepProgress: 50 }));
  const end = describeProcessingStage(processing({ currentStep: 'transcription', stepProgress: 100 }));

  assertClose(start.fraction, pipelineFraction(TRANSCRIPTION_INDEX));
  assertClose(middle.fraction, pipelineFraction(TRANSCRIPTION_INDEX + 0.5));
  assertClose(end.fraction, pipelineFraction(TRANSCRIPTION_INDEX + 1));
  assert.ok(start.fraction < middle.fraction && middle.fraction < end.fraction);
});

test('the reading is exposed rounded for display', () => {
  const stage = describeProcessingStage(processing({ currentStep: 'transcription', stepProgress: 42.5 }));

  assert.equal(stage.stepPercent, 43);
});

test('a reading is clamped into 0-100', () => {
  assert.equal(describeProcessingStage(processing({ currentStep: 'transcription', stepProgress: 140 })).stepPercent, 100);
  assert.equal(describeProcessingStage(processing({ currentStep: 'transcription', stepProgress: -5 })).stepPercent, 0);
});

test('a non-numeric reading is ignored rather than rendered', () => {
  for (const stepProgress of [null, undefined, '', 'NaN', {}]) {
    const stage = describeProcessingStage(processing({ currentStep: 'transcription', stepProgress }));
    assert.equal(stage.stepPercent, null, `stepProgress=${JSON.stringify(stepProgress)}`);
    assertClose(stage.fraction, pipelineFraction(TRANSCRIPTION_INDEX), `stepProgress=${JSON.stringify(stepProgress)}`);
  }
});

test('a numeric string from the projection is accepted', () => {
  // SQLite can hand a JSON scalar back as text depending on the driver.
  assert.equal(describeProcessingStage(processing({ currentStep: 'transcription', stepProgress: '42.5' })).stepPercent, 43);
});

test('a long-workflow session shows boundary detection, not a step gauge', () => {
  const stage = describeProcessingStage(processing({ workflow: 'long', currentStep: 'transcription', stepProgress: 90 }));

  assert.equal(stage.label, 'Detecting student boundaries');
  // A reading that belongs to some other step must not be borrowed: a bar fed
  // from a stale value would sit still for the whole run and look like a hang.
  assert.equal(stage.stepPercent, null);
  assert.equal(stage.fraction, PROCESSING_FLOOR);
});

test('a running detector moves the long-workflow bar', () => {
  const stage = describeProcessingStage(
    processing({ workflow: 'long', currentStep: 'person_detection', stepProgress: 50 }),
  );

  assert.equal(stage.label, 'Detecting student boundaries');
  assert.equal(stage.stepPercent, 50);
  // Halfway along the span the segmentation step owns: 0.15 -> 0.95.
  assert.ok(Math.abs(stage.fraction - 0.55) < 1e-9, `unexpected ${stage.fraction}`);
});

test('the long-workflow bar starts above empty and stops short of full', () => {
  const start = describeProcessingStage(
    processing({ workflow: 'long', currentStep: 'bell_detection', stepProgress: 0 }),
  );
  const end = describeProcessingStage(
    processing({ workflow: 'long', currentStep: 'bell_detection', stepProgress: 100 }),
  );

  assert.equal(start.label, 'Detecting bell boundaries');
  assert.ok(start.fraction > 0 && start.fraction < 0.2, `unexpected ${start.fraction}`);
  // Writing the clip list and flipping the status still follow the last frame.
  assert.ok(end.fraction > 0.9 && end.fraction < 1, `unexpected ${end.fraction}`);
});

test('a detector that has not reported yet sits at the start of its span', () => {
  const stage = describeProcessingStage(processing({ workflow: 'long', currentStep: 'person_detection' }));

  assert.equal(stage.stepPercent, null);
  assert.equal(stage.fraction, PROCESSING_FLOOR);
});

test('the long-workflow gauge survives a session with no step recorded', () => {
  const stage = describeProcessingStage(processing({ workflow: 'long' }));

  assert.equal(stage.label, 'Detecting student boundaries');
  // Not the floor: the job may turn out to be a join, whose span is below it.
  assert.equal(stage.fraction, 0.1);
});

test('an unrecognised step falls back to a generic stage', () => {
  const stage = describeProcessingStage(processing({ currentStep: 'something_new', stepProgress: 50 }));

  assert.equal(stage.label, 'Processing');
  assert.equal(stage.fraction, 0.15);
});

test('a running last step never reads as complete', () => {
  const [lastStep] = PIPELINE_STAGE_SEQUENCE[PIPELINE_STAGE_SEQUENCE.length - 1];
  const stage = describeProcessingStage(processing({ currentStep: lastStep, stepProgress: 100 }));

  assert.ok(stage.fraction < 1);
});

test('the label carries the streamed percentage only when there is one', () => {
  assert.equal(
    formatProcessingStageLabel(describeProcessingStage(processing({ currentStep: 'transcription', stepProgress: 42 }))),
    'Transcribing speech · 42%',
  );
  assert.equal(
    formatProcessingStageLabel(describeProcessingStage(processing({ currentStep: 'transcription' }))),
    'Transcribing speech',
  );
  assert.equal(formatProcessingStageLabel(null), '');
});

test('a session recorded before the engine rename still gauges', () => {
  // Old payloads carry the 'whisperx' step key; their cards must not fall back
  // to the generic "Processing" stage.
  const stage = describeProcessingStage(processing({ currentStep: 'whisperx', stepProgress: 50 }));

  assert.equal(stage.label, 'Transcribing speech');
  assert.equal(stage.stepPercent, 50);
  assert.equal(canonicalStepId('whisperx'), 'transcription');
  assert.equal(canonicalStepId('content_scoring'), 'content_scoring');
  assert.equal(canonicalStepId(undefined), '');
});

// ---------------------------------------------------------------------------
// `steps`: PARALLEL_SCORING can run the content and communication branches at
// once, so the card must gauge whichever is "most advanced" by its own
// reading rather than collapsing both onto one currentStep/stepProgress pair.
// ---------------------------------------------------------------------------

const COMMUNICATION_INDEX = PIPELINE_STAGE_SEQUENCE.findIndex(([step]) => step === 'communication_scoring');
const CONTENT_INDEX = PIPELINE_STAGE_SEQUENCE.findIndex(([step]) => step === 'content_scoring');

test('a steps-less entry produces exactly the previous results', () => {
  // No `steps`, an empty one, and a non-object all fall back unchanged.
  for (const steps of [undefined, null, {}, 'not-an-object']) {
    const stage = describeProcessingStage(processing({ currentStep: 'transcription', stepProgress: 42, steps }));
    assert.equal(stage.label, 'Transcribing speech');
    assert.equal(stage.stepPercent, 42);
  }
});

test('both branches running: the label and percentage belong to the more advanced one', () => {
  const stage = describeProcessingStage(
    processing({
      currentStep: 'communication_scoring', // stale/irrelevant once `steps` is present
      stepProgress: 999,
      steps: {
        communication_scoring: { status: 'running', progress: 70 },
        content_scoring: { status: 'running', progress: 40 },
      },
    }),
  );

  assert.equal(stage.label, 'Scoring content');
  assert.equal(stage.stepPercent, 40);
});

test('completing one branch never lowers the fraction', () => {
  const bothRunning = describeProcessingStage(
    processing({
      steps: {
        communication_scoring: { status: 'running', progress: 80 },
        content_scoring: { status: 'running', progress: 10 },
      },
    }),
  );
  const communicationDone = describeProcessingStage(
    processing({
      steps: {
        communication_scoring: { status: 'completed' },
        content_scoring: { status: 'running', progress: 10 },
      },
    }),
  );

  assert.ok(
    communicationDone.fraction >= bothRunning.fraction,
    `${communicationDone.fraction} should be >= ${bothRunning.fraction}`,
  );
  // The bar must not drop to a bare "Processing" while content is still
  // demonstrably running.
  assert.equal(communicationDone.label, 'Scoring content');
  assert.equal(communicationDone.stepPercent, 10);
});

test('content finishing first hands the label to the still-running communication step', () => {
  const stage = describeProcessingStage(
    processing({
      steps: {
        communication_scoring: { status: 'running' },
        content_scoring: { status: 'completed' },
      },
    }),
  );

  assert.equal(stage.label, 'Scoring communication');
  assert.equal(stage.stepPercent, null);
  // One completed (1 credit) + one running with no reading (no credit until it
  // reports) = 1 of the 9 slices.
  assertClose(stage.fraction, pipelineFraction(1));
});

test('both branches completed advances to the next sequence step', () => {
  const stage = describeProcessingStage(
    processing({
      steps: {
        communication_scoring: { status: 'completed' },
        content_scoring: { status: 'completed' },
      },
    }),
  );

  assert.equal(stage.label, 'Saving results');
  assert.equal(stage.stepPercent, null);
  assertClose(stage.fraction, pipelineFraction(2));
});

test('a legacy whisperx entry in `steps` still occupies the transcription slot', () => {
  const stage = describeProcessingStage(
    processing({
      steps: {
        audio_extraction: { status: 'completed' },
        whisperx: { status: 'running', progress: 50 },
      },
    }),
  );

  assert.equal(stage.label, 'Transcribing speech');
  assert.equal(stage.stepPercent, 50);
  assertClose(stage.fraction, pipelineFraction(TRANSCRIPTION_INDEX + 0.5));
});

test('an unrecognised key in `steps` is ignored rather than crashing the gauge', () => {
  const stage = describeProcessingStage(
    processing({
      steps: {
        some_future_step: { status: 'running', progress: 90 },
        content_scoring: { status: 'running', progress: 40 },
      },
    }),
  );

  assert.equal(stage.label, 'Scoring content');
  assert.equal(stage.stepPercent, 40);
});

test('steps credits stay below one full slice per step, keeping the total under 1', () => {
  const everythingRunningAtOneHundred = Object.fromEntries(
    PIPELINE_STAGE_SEQUENCE.map(([step]) => [step, { status: 'running', progress: 100 }]),
  );
  const stage = describeProcessingStage(processing({ steps: everythingRunningAtOneHundred }));

  assert.ok(stage.fraction < 1, `unexpected ${stage.fraction}`);
  assertClose(stage.fraction, pipelineFraction(PIPELINE_STAGE_SEQUENCE.length));
});

test('steps sanity indices used above are the ones this suite assumes', () => {
  assert.ok(COMMUNICATION_INDEX >= 0 && CONTENT_INDEX > COMMUNICATION_INDEX);
});

// ---------------------------------------------------------------------------
// Monotonic: CLAUDE.md promises the bar never moves backwards during a run.
// Each sequence below is the list projections a real run passes through, in
// the order the backend writes them (`_set_pipeline_step_state` clears a
// step's reading when it starts; `record_progress` then streams 0..100).
// ---------------------------------------------------------------------------

function assertNeverMovesBack(name, entries) {
  let previous = null;
  for (const [index, entry] of entries.entries()) {
    const stage = describeProcessingStage(entry);
    assert.notEqual(stage, null, `${name}: entry ${index} is in flight`);
    if (previous !== null) {
      assert.ok(
        stage.fraction >= previous.fraction,
        `${name}: entry ${index} (${stage.label}) dropped the bar ${previous.fraction} -> ${stage.fraction}`,
      );
    }
    previous = stage;
  }
}

const done = { status: 'completed' };
const running = (progress) => (progress === undefined ? { status: 'running' } : { status: 'running', progress });

test('the first reading of a step never lowers the bar (finding: 0.222 -> 0.117)', () => {
  const silent = describeProcessingStage(
    processing({ steps: { audio_extraction: done, transcription: running() } }),
  );
  const fivePercent = describeProcessingStage(
    processing({ steps: { audio_extraction: done, transcription: running(5) } }),
  );

  assert.ok(fivePercent.fraction >= silent.fraction, `${silent.fraction} -> ${fivePercent.fraction}`);
});

test('starting the first step never lowers the bar below queued (finding: 0.1 -> 0.0)', () => {
  const queued = describeProcessingStage({ status: 'queued' });
  const firstStep = describeProcessingStage(processing({ steps: { audio_extraction: running(0) } }));

  assert.ok(firstStep.fraction >= queued.fraction, `${queued.fraction} -> ${firstStep.fraction}`);
});

test('a standard run with parallel scoring never moves the bar back', () => {
  const upToNormalization = { audio_extraction: done, transcription: done, transcript_normalization: done };
  const upToScoring = { ...upToNormalization, llm_preprocess: { status: 'skipped' } };
  assertNeverMovesBack('standard', [
    { status: 'assembling' },
    { status: 'queued' },
    processing(),
    processing({ steps: {} }),
    processing({ steps: { audio_extraction: running() } }),
    processing({ steps: { audio_extraction: done } }),
    processing({ steps: { audio_extraction: done, transcription: running() } }),
    processing({ steps: { audio_extraction: done, transcription: running(0) } }),
    processing({ steps: { audio_extraction: done, transcription: running(5) } }),
    processing({ steps: { audio_extraction: done, transcription: running(100) } }),
    processing({ steps: { audio_extraction: done, transcription: done } }),
    processing({ steps: { audio_extraction: done, transcription: done, transcript_normalization: running() } }),
    processing({ steps: upToNormalization }),
    processing({ steps: upToScoring }),
    processing({ steps: { ...upToScoring, audio_professionalism: running(), content_scoring: running() } }),
    processing({ steps: { ...upToScoring, audio_professionalism: running(), content_scoring: running(40) } }),
    processing({ steps: { ...upToScoring, audio_professionalism: done, content_scoring: running(40) } }),
    processing({
      steps: { ...upToScoring, audio_professionalism: done, communication_scoring: running(), content_scoring: running(80) },
    }),
    processing({
      steps: { ...upToScoring, audio_professionalism: done, communication_scoring: running(), content_scoring: done },
    }),
    processing({
      steps: { ...upToScoring, audio_professionalism: done, communication_scoring: done, content_scoring: done },
    }),
    processing({
      steps: {
        ...upToScoring,
        audio_professionalism: done,
        communication_scoring: done,
        content_scoring: done,
        assessment_persistence: running(),
      },
    }),
  ]);
});

test('a row with no `steps` (legacy scalar path) never moves the bar back', () => {
  assertNeverMovesBack('legacy', [
    { status: 'queued' },
    processing(),
    processing({ currentStep: 'audio_extraction' }),
    processing({ currentStep: 'audio_extraction', stepProgress: 0 }),
    processing({ currentStep: 'whisperx' }),
    processing({ currentStep: 'whisperx', stepProgress: 5 }),
    processing({ currentStep: 'whisperx', stepProgress: 100 }),
    processing({ currentStep: 'transcript_normalization' }),
    processing({ currentStep: 'content_scoring' }),
    processing({ currentStep: 'assessment_persistence' }),
  ]);
});

test('a long-workflow split never moves the bar back', () => {
  const long = (fields) => processing({ workflow: 'long', ...fields });
  assertNeverMovesBack('long', [
    { status: 'queued' },
    long(),
    long({ currentStep: 'person_detection' }),
    long({ currentStep: 'person_detection', stepProgress: 0 }),
    long({ currentStep: 'person_detection', stepProgress: 5 }),
    long({ currentStep: 'person_detection', stepProgress: 100 }),
  ]);
  assertNeverMovesBack('long, bell', [{ status: 'queued' }, long(), long({ currentStep: 'bell_detection' })]);
});

test('a running join reads "Joining recordings" on its own span below the processing floor', () => {
  const steps = (progress) => ({ stitching: { status: 'running', progress } });
  const start = describeProcessingStage(processing({ steps: steps(null) }));
  assert.equal(start.label, 'Joining recordings');
  assert.equal(start.stepPercent, null);
  assertClose(start.fraction, 0.1, 'no reading sits at the queued mark');
  const half = describeProcessingStage(processing({ steps: steps(50) }));
  assertClose(half.fraction, 0.125);
  assert.equal(formatProcessingStageLabel(half), 'Joining recordings · 50%');
  const done = describeProcessingStage(processing({ steps: steps(100) }));
  assertClose(done.fraction, PROCESSING_FLOOR, 'the end of the join meets the processing floor');
});

test('a running join wins over a long workflow gauge', () => {
  const stage = describeProcessingStage(
    processing({ workflow: 'long', currentStep: 'stitching', stepProgress: 40, steps: { stitching: { status: 'running', progress: 40 } } }),
  );
  assert.equal(stage.label, 'Joining recordings');
  assertClose(stage.fraction, 0.12);
});

test('a finished join does not distort the pipeline or segmentation gauges', () => {
  const stitching = { status: 'completed', progress: 100 };
  const withJoin = describeProcessingStage(
    processing({ steps: { stitching, transcription: { status: 'running', progress: 50 } } }),
  );
  const without = describeProcessingStage(processing({ steps: { transcription: { status: 'running', progress: 50 } } }));
  assert.deepEqual(withJoin, without);
  const long = describeProcessingStage(
    processing({ workflow: 'long', currentStep: 'person_detection', stepProgress: 50, steps: { stitching } }),
  );
  assert.equal(long.label, 'Detecting student boundaries');
  assertClose(long.fraction, 0.15 + 0.8 * 0.5);
});

test('a failed join is not in flight and shows nothing special', () => {
  assert.equal(describeProcessingStage({ status: 'failed', steps: { stitching: { status: 'failed' } } }), null);
});

// The job claim, the join's own writes, the hand-off and the next job's claim
// are separate session writes, so a list poll can land after any of them.
test('a joined recording never moves the bar back, whichever workflow follows', () => {
  const joined = { stitching: { status: 'completed', progress: 98 } };
  const joining = (state) => ({ steps: { stitching: state }, currentStep: 'stitching', stepProgress: state.progress ?? null });
  const join = (workflow) => [
    { status: 'assembling', workflow },
    { status: 'queued', workflow, steps: null },
    { status: 'processing', workflow, steps: {} },
    { status: 'processing', workflow, ...joining({ status: 'running' }) },
    { status: 'processing', workflow, ...joining({ status: 'running', progress: 1 }) },
    { status: 'processing', workflow, ...joining({ status: 'running', progress: 99 }) },
    { status: 'queued', workflow, steps: joined },
    { status: 'processing', workflow, steps: joined },
  ];
  assertNeverMovesBack('joined, standard', [
    ...join('standard'),
    processing({ steps: { ...joined, audio_extraction: running() }, currentStep: 'audio_extraction' }),
    processing({ steps: { ...joined, audio_extraction: done, transcription: running(5) }, currentStep: 'transcription' }),
  ]);
  assertNeverMovesBack('joined, long', [
    ...join('long'),
    processing({ workflow: 'long', steps: { ...joined, person_detection: running() }, currentStep: 'person_detection' }),
    processing({
      workflow: 'long', steps: { ...joined, person_detection: running(5) }, currentStep: 'person_detection', stepProgress: 5,
    }),
  ]);
});

test('a retried join starts at its own span, not at the next workflow\'s', () => {
  assertNeverMovesBack('retry', [
    { status: 'queued', steps: { stitching: { status: 'failed', progress: 40 } } },
    processing({ steps: { stitching: { status: 'failed', progress: 40 } } }),
    processing({ steps: { stitching: running() } }),
  ]);
});
