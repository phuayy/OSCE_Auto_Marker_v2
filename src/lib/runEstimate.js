import { PipelineStep, SegmentationMethod, SessionStatus, StepStatus, Workflow } from './enums.js';
import { canonicalStepId, describeProcessingStage } from './processingStage.js';
// When will the work in flight finish? (pure)
//
// The card's gauge says how far a run is; this says how long is left. A step's
// own percentage only speaks for that step, and the steps still to come differ
// by orders of magnitude (normalising a transcript takes a second, transcribing
// it minutes), so the estimate leans on each step's usual length on this
// deployment: `typical`, the medians `GET /api/sessions/run-estimates` learns
// from finished runs (app/domain/run_estimates.py). With no history yet it
// falls back to extrapolating the gauge itself from the time the run has taken.
//
// The answer is deliberately rough and is worded that way (formatEstimate):
// exact seconds under a minute, minutes under half an hour, then half hours.

// A step that is running but has reported less than this is too early to
// extrapolate from: 1% after 30 s would read as 50 minutes.
const MIN_PROGRESS_SHARE = 0.03;
// A running step that has used up its usual time (and reports nothing) is
// still said to need a little more, never none.
const OVERRUN_SHARE = 0.1;
// The recording's length counts per minute only when it is long enough to say
// something, the rule the server applies to the history.
const MIN_SCALED_SECONDS = 30;

// The standard run, in the order the pipeline takes it. The two scoring
// branches run at once (PARALLEL_SCORING, on by default): audio
// professionalism then communication, beside content.
const BEFORE_SCORING = [
  PipelineStep.AUDIO_EXTRACTION,
  PipelineStep.TRANSCRIPTION,
  PipelineStep.TRANSCRIPT_NORMALIZATION,
  PipelineStep.LLM_PREPROCESS,
];
const COMMUNICATION_BRANCH = [PipelineStep.AUDIO_PROFESSIONALISM, PipelineStep.COMMUNICATION_SCORING];
const CONTENT_BRANCH = [PipelineStep.CONTENT_SCORING];
const AFTER_SCORING = [PipelineStep.ASSESSMENT_PERSISTENCE];
// Steps a run may not take at all (the LLM clean-up is a setting) or that take
// no time worth naming: with no history they count as nothing, instead of
// leaving the whole estimate unknown.
const OPTIONAL_STEPS = new Set([
  PipelineStep.LLM_PREPROCESS,
  PipelineStep.TRANSCRIPT_NORMALIZATION,
  PipelineStep.ASSESSMENT_PERSISTENCE,
]);
// Steps that hold the accelerator (GPU_SLOTS): however many runs overlap, only
// that many of these advance at once.
const GPU_STEPS = new Set([PipelineStep.TRANSCRIPTION, PipelineStep.PERSON_DETECTION]);

const PROCESSING_FLOOR = 0.15;

function ownValue(record, key) {
  return record && typeof record === 'object' && Object.hasOwn(record, key) ? record[key] : undefined;
}

function finiteNumber(value) {
  if (value === null || value === undefined || value === '') return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

function parseMs(value) {
  if (!value) return null;
  const ms = Date.parse(String(value));
  return Number.isFinite(ms) ? ms : null;
}

// The step states of a projection row, keyed by canonical step id (a legacy
// `whisperx` key answers for `transcription`).
function canonicalSteps(entry) {
  const steps = new Map();
  const raw = entry?.steps;
  if (!raw || typeof raw !== 'object') return steps;
  for (const [name, state] of Object.entries(raw)) {
    if (state && typeof state === 'object') steps.set(canonicalStepId(name), state);
  }
  return steps;
}

function recordingSeconds(entry) {
  const seconds = finiteNumber(entry?.media?.durationSeconds);
  return seconds !== null && seconds >= MIN_SCALED_SECONDS ? seconds : null;
}

// The usual length of `step` for this recording, or null with no history.
export function typicalStepSeconds(typical, step, durationSeconds = null) {
  const record = ownValue(typical, step);
  if (!record) return null;
  const perMinute = finiteNumber(record.secondsPerMinute);
  if (durationSeconds !== null && perMinute !== null) return Math.max(0, (perMinute * durationSeconds) / 60);
  const seconds = finiteNumber(record.seconds);
  return seconds === null ? null : Math.max(0, seconds);
}

// Seconds left in one step, from its state and its usual length; null when
// neither says anything.
export function stepRemainingSeconds(state, typicalSeconds, nowMs) {
  const status = String(state?.status || '').toLowerCase();
  if (status === StepStatus.COMPLETED || status === StepStatus.SKIPPED) return 0;
  if (status !== StepStatus.RUNNING) return typicalSeconds;
  const startedMs = parseMs(state?.startedAt);
  const elapsed = startedMs === null ? null : Math.max(0, (nowMs - startedMs) / 1000);
  const percent = finiteNumber(state?.progress);
  const share = percent === null ? null : Math.min(Math.max(percent, 0), 100) / 100;
  if (share !== null && share >= 1) return 0;
  if (share !== null && share >= MIN_PROGRESS_SHARE && elapsed !== null) {
    const extrapolated = (elapsed * (1 - share)) / share;
    if (typicalSeconds === null) return extrapolated;
    // Early on the usual length knows more than a few percent do; near the
    // end the step's own pace does. Weighted by how far the step is.
    return share * extrapolated + (1 - share) * typicalSeconds * (1 - share);
  }
  if (typicalSeconds === null) return null;
  const left = typicalSeconds - (elapsed ?? 0);
  return Math.max(left, typicalSeconds * OVERRUN_SHARE);
}

// Remaining seconds over a list of steps run one after another; null when a
// required step has nothing to go on. Also accumulates GPU-bound seconds.
function sequenceRemaining(stepIds, steps, typical, durationSeconds, nowMs, gpu) {
  let total = 0;
  for (const step of stepIds) {
    const state = steps.get(step);
    const typicalSeconds = typicalStepSeconds(typical, step, durationSeconds);
    let left = stepRemainingSeconds(state, typicalSeconds, nowMs);
    if (left === null) {
      if (!OPTIONAL_STEPS.has(step) || state) return null;
      left = 0;
    }
    if (GPU_STEPS.has(step)) gpu.seconds += left;
    total += left;
  }
  return total;
}

function segmentationStep(entry) {
  const current = canonicalStepId(entry?.currentStep);
  if (current === PipelineStep.PERSON_DETECTION || current === PipelineStep.BELL_DETECTION) return current;
  return String(entry?.segmentation || '').toLowerCase() === SegmentationMethod.BELLS
    ? PipelineStep.BELL_DETECTION
    : PipelineStep.PERSON_DETECTION;
}

function historyRemaining(entry, typical, nowMs, gpu) {
  const steps = canonicalSteps(entry);
  const durationSeconds = recordingSeconds(entry);
  let total = 0;
  // A join still to finish comes first (its length is the parts', which the
  // session does not know yet: the plain median).
  const stitch = steps.get(PipelineStep.STITCHING);
  if (stitch && String(stitch.status || '').toLowerCase() !== StepStatus.COMPLETED) {
    const left = stepRemainingSeconds(stitch, typicalStepSeconds(typical, PipelineStep.STITCHING), nowMs);
    if (left === null) return null;
    total += left;
  }
  if (entry?.workflow === Workflow.LONG) {
    const left = sequenceRemaining([segmentationStep(entry)], steps, typical, durationSeconds, nowMs, gpu);
    return left === null ? null : total + left;
  }
  const before = sequenceRemaining(BEFORE_SCORING, steps, typical, durationSeconds, nowMs, gpu);
  const communication = sequenceRemaining(COMMUNICATION_BRANCH, steps, typical, durationSeconds, nowMs, gpu);
  const content = sequenceRemaining(CONTENT_BRANCH, steps, typical, durationSeconds, nowMs, gpu);
  const after = sequenceRemaining(AFTER_SCORING, steps, typical, durationSeconds, nowMs, gpu);
  if ([before, communication, content, after].includes(null)) return null;
  return total + before + Math.max(communication, content) + after;
}

// No history: extrapolate the card's own bar from the time the run has taken.
function progressRemaining(entry, nowMs) {
  if (String(entry?.status || '').toLowerCase() !== SessionStatus.PROCESSING) return null;
  const stage = describeProcessingStage(entry);
  const startedMs = parseMs(entry?.pipelineStartedAt);
  if (!stage || startedMs === null) return null;
  const share = (stage.fraction - PROCESSING_FLOOR) / (1 - PROCESSING_FLOOR);
  if (!(share >= 0.05) || share >= 1) return null;
  const elapsed = Math.max(0, (nowMs - startedMs) / 1000);
  return (elapsed * (1 - share)) / share;
}

// Seconds until this in-flight session's run finishes — not counting any wait
// for a free slot — or null when there is nothing to go on. `gpuSeconds` is the
// part of it that needs the accelerator.
export function estimateRemaining(entry, model, nowMs = Date.now()) {
  const status = String(entry?.status || '').toLowerCase();
  if (![SessionStatus.ASSEMBLING, SessionStatus.QUEUED, SessionStatus.PROCESSING].includes(status)) return null;
  const gpu = { seconds: 0 };
  const fromHistory = historyRemaining(entry, model?.typical, nowMs, gpu);
  if (fromHistory !== null) return { seconds: fromHistory, gpuSeconds: gpu.seconds, basis: 'history' };
  const fromProgress = progressRemaining(entry, nowMs);
  if (fromProgress !== null) return { seconds: fromProgress, gpuSeconds: 0, basis: 'progress' };
  return null;
}

// When everything in flight will be done: each run's remaining time placed on
// the queue's slots (`workerSlots`; running ones first, then the queued in the
// order the queue takes them), and never sooner than the accelerator can get
// through the GPU-bound part of it all. `finishes` maps each estimated run's
// id to when it should be done, its wait for a slot included, which is what a
// queued card shows. `unknown` counts runs with no estimate, which the total
// leaves out.
export function estimateAllFinished(entries, model, nowMs = Date.now()) {
  const slotCount = Math.max(1, Math.floor(finiteNumber(model?.workerSlots) ?? 1));
  const gpuSlots = Math.max(0, Math.floor(finiteNumber(model?.gpuSlots) ?? 0));
  const slots = new Array(slotCount).fill(0);
  const running = [];
  const waiting = [];
  const finishes = new Map();
  let unknown = 0;
  let gpuSeconds = 0;
  for (const entry of Array.isArray(entries) ? entries : []) {
    const estimate = estimateRemaining(entry, model, nowMs);
    if (!estimate) {
      if (estimateRemainingApplies(entry)) unknown += 1;
      continue;
    }
    gpuSeconds += estimate.gpuSeconds;
    const placed = { id: entry.id, seconds: estimate.seconds };
    (String(entry.status).toLowerCase() === SessionStatus.PROCESSING ? running : waiting).push(placed);
  }
  for (const { id, seconds } of [...running, ...waiting]) {
    let earliest = 0;
    for (let index = 1; index < slots.length; index += 1) if (slots[index] < slots[earliest]) earliest = index;
    slots[earliest] += seconds;
    if (id !== undefined && id !== null) finishes.set(String(id), slots[earliest]);
  }
  const counted = running.length + waiting.length;
  if (counted === 0) return { seconds: null, counted, unknown, finishes };
  const seconds = Math.max(...slots, gpuSlots > 0 ? gpuSeconds / gpuSlots : 0);
  return { seconds, counted, unknown, finishes };
}

function estimateRemainingApplies(entry) {
  const status = String(entry?.status || '').toLowerCase();
  return [SessionStatus.ASSEMBLING, SessionStatus.QUEUED, SessionStatus.PROCESSING].includes(status);
}

// The estimate in words, as rough as it is: "45 s" under a minute (to 5 s),
// whole minutes under ten, five-minute steps under half an hour, then half
// hours ("within 1 h 30 min"). Always rounded up, so a run is "within" it.
export function formatEstimate(seconds) {
  const value = finiteNumber(seconds);
  if (value === null || value < 0) return '';
  if (value < 60) return `about ${Math.max(5, Math.ceil(value / 5) * 5)} s`;
  const minutes = Math.ceil(value / 60);
  if (minutes <= 10) return `within ${minutes} min`;
  if (minutes < 30) return `within ${Math.ceil(minutes / 5) * 5} min`;
  const halfHours = Math.ceil(value / 1800);
  const hours = Math.floor(halfHours / 2);
  const half = halfHours % 2 === 1;
  if (hours === 0) return 'within 30 min';
  return `within ${hours} h${half ? ' 30 min' : ''}`;
}

// The wall-clock time `seconds` from now, as "3:40 PM" in the reader's locale.
export function formatFinishClock(seconds, nowMs = Date.now(), locale = undefined) {
  const value = finiteNumber(seconds);
  if (value === null) return '';
  return new Date(nowMs + value * 1000).toLocaleTimeString(locale, { hour: 'numeric', minute: '2-digit' });
}
