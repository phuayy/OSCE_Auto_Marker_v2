// What "Re-score" offers, sends and says.
//
// Re-score redoes the content and/or communication marking of a session on the
// transcript it already has (`POST /sessions/{id}/rescore`, and
// `/sessions/{id}/clips/rescore` for a long recording's clips) — the cheap
// alternative to Re-run, which transcribes again. The server is the authority
// on every refusal; this module only keeps the button from offering what it
// would refuse, and words what came back.
//
// Pure: no React, no fetch (see test/rescoreAction.test.mjs).

import { PipelineStep, RescoreCode, ScoringBranch, SessionStatus, StepStatus } from './enums.js';
import { isLongEntry } from './rerunAction.js';
import { lookupTable } from './lookupTable.js';

const RESCORABLE_STATUSES = new Set([SessionStatus.COMPLETED, SessionStatus.FAILED, SessionStatus.CANCELLED]);

/** The choices the dialog offers, in the order it shows them. */
export const RESCORE_BRANCH_OPTIONS = Object.freeze([
  { branch: ScoringBranch.CONTENT, label: 'Content' },
  { branch: ScoringBranch.COMMUNICATION, label: 'Communication' },
]);

/**
 * What the dialog tells the examiner is kept. Marks are redone against each
 * session's own case study and communication rubric version (a clip against its
 * recording's, as they are now), not "the current rubric": the communication
 * version is the one picked below, or the session's pin.
 */
export const RESCORE_KEPT_NOTE =
  'The transcript and audio professionalism are kept. Marks are redone with the current model settings, against the session’s case study and communication rubric version; a clip uses its recording’s.';

/**
 * The rubric picker's first option: send no version, so the server keeps each
 * session's pin — except a clip child, which takes its recording's choice
 * (`clips`: the recording's clip batch; `clipChild`: one clip re-scored on its own).
 */
export function rescoreRubricKeepLabel({ clips = false, clipChild = false } = {}) {
  return clips || clipChild ? 'The recording’s rubric version' : 'Keep the version each session was marked against';
}

export function rescoreEndpoint(sessionId, { clips = false } = {}) {
  return `/api/sessions/${encodeURIComponent(sessionId)}/${clips ? 'clips/' : ''}rescore`;
}

/**
 * What to send for a choice `payload` (from `rescorePayload`): one session, a
 * long recording's clips, or — given `sessionIds` — several sessions in one
 * bulk request (`POST /sessions/bulk`, which spends the hourly budget once and
 * answers per session). Returns `{ url, json }`.
 */
export function rescoreRequest({ sessionId, sessionIds, clips = false }, payload) {
  if (Array.isArray(sessionIds)) {
    return { url: '/api/sessions/bulk', json: { action: 'rescore', sessionIds: [...sessionIds], options: payload } };
  }
  return { url: rescoreEndpoint(sessionId, { clips }), json: payload };
}

function stepsOf(source) {
  const steps = source?.steps ?? source?.pipeline?.steps;
  return steps && typeof steps === 'object' ? steps : null;
}

function isLongSource(source) {
  // A full session records its clips under outputs; a list entry says `hasVideoClips`.
  const clips = source?.outputs?.videoClips;
  return isLongEntry(source) || (!source?.parentSessionId && Array.isArray(clips) && clips.length > 0);
}

/**
 * Whether Re-score is offered for a list entry or a full session:
 * `{ available: true }` or `{ available: false, reason }`.
 *
 * A standard session or a clip child that ended (completed, failed or stopped)
 * with its transcription finished. A row with no `steps` at all predates the
 * per-step record: a completed one must have transcribed, an unfinished one
 * cannot be vouched for.
 */
export function rescoreAvailability(source) {
  if (!source) return { available: false, reason: 'No session.' };
  if (isLongSource(source)) {
    return { available: false, reason: 'A long recording is not scored itself. Re-score its clips instead.' };
  }
  const status = String(source.status || '');
  if (!RESCORABLE_STATUSES.has(status)) {
    return { available: false, reason: 'Available once the session has finished processing.' };
  }
  const steps = stepsOf(source);
  const transcribed = steps
    ? [PipelineStep.TRANSCRIPTION, PipelineStep.WHISPERX].some(
        (name) => steps[name]?.status === StepStatus.COMPLETED,
      )
    : status === SessionStatus.COMPLETED;
  if (!transcribed) {
    return { available: false, reason: 'This session has no transcript yet. Use Re-run to start it again.' };
  }
  return { available: true };
}

/**
 * The request body for a choice `{ content: boolean, communication: boolean }`,
 * or null when nothing is chosen. `communicationRubricVersionId` re-pins the
 * communication rubric; it is sent only with the communication branch (the
 * server refuses it otherwise), and a blank one is not sent at all.
 */
export function rescorePayload(choice, { communicationRubricVersionId = '' } = {}) {
  const branches = RESCORE_BRANCH_OPTIONS.filter(({ branch }) => Boolean(choice?.[branch])).map(
    ({ branch }) => branch,
  );
  if (branches.length === 0) return null;
  const versionId = String(communicationRubricVersionId || '').trim();
  return versionId && branches.includes(ScoringBranch.COMMUNICATION)
    ? { branches, communicationRubricVersionId: versionId }
    : { branches };
}

// Words for why a clip was skipped, by the server's stable `code`. A code this
// build does not know is still counted, just not explained.
const SKIP_REASONS = lookupTable({
  [RescoreCode.NO_TRANSCRIPT]: 'no transcript',
  [RescoreCode.NOT_ASSESSED]: 'not assessed yet',
  [RescoreCode.IN_FLIGHT]: 'still processing',
});

/**
 * The notice for an answer: a single session's `{ session, job }` or a clip
 * batch's `{ results }` — "12 re-scoring, 2 skipped: no transcript".
 */
export function describeRescoreResult(response) {
  if (!Array.isArray(response?.results)) {
    return 'Re-score queued. The transcript is kept; track its stage on the session card.';
  }
  const queued = response.results.filter((result) => result.ok).length;
  const skipped = response.results.filter((result) => !result.ok);
  if (queued === 0 && skipped.length === 0) {
    return 'Nothing to re-score: none of this recording’s clips has been assessed yet.';
  }
  const parts = [`${queued} re-scoring`];
  if (skipped.length > 0) {
    const reasons = [...new Set(skipped.map((result) => SKIP_REASONS[result.code]).filter(Boolean))];
    parts.push(`${skipped.length} skipped${reasons.length > 0 ? `: ${reasons.join(', ')}` : ''}`);
  }
  return parts.join(', ');
}
