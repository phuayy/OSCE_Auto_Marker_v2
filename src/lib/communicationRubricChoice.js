// Which communication rubric version a session is marked against, when that
// may change, and what the choice says (pure).
//
// The server is the authority (PUT /sessions/{id}/communication-rubric); the
// availability mirrors its refusals, in the same order and words, like
// lib/caseStudySwap.js does for the case study.

import { IN_FLIGHT_STATUSES, OutputKey, Workflow } from './enums.js';
import { isActiveVersion } from './rubricVersions.js';

export function communicationRubricEndpoint(sessionId) {
  return `/api/sessions/${encodeURIComponent(sessionId)}/communication-rubric`;
}

/** The version a new choice starts on: the one in use, else the newest. */
export function defaultVersionId(versions) {
  const list = Array.isArray(versions) ? versions : [];
  const active = list.find(isActiveVersion);
  if (active) return active.id;
  const newest = list.reduce((best, v) => (!best || v.versionNumber > best.versionNumber ? v : best), null);
  return newest?.id ?? null;
}

/** "Version 3 · Title (latest)": the active version is the latest in use. */
export function versionOptionLabel(version) {
  const title = typeof version?.title === 'string' ? version.title.trim() : '';
  const base = `Version ${version?.versionNumber}${title ? ` · ${title}` : ''}`;
  return isActiveVersion(version) ? `${base} (latest)` : base;
}

/** `{ allowed: true, reason: null }`, or `{ allowed: false, reason }` in the server's words. */
export function communicationRubricChangeAvailability(session) {
  if (session?.parentSessionId) {
    return { allowed: false, reason: 'Change the communication rubric on the recording it was cut from.' };
  }
  if (IN_FLIGHT_STATUSES.has(String(session?.status || '').toLowerCase())) {
    return { allowed: false, reason: 'This session is being processed; wait for it to finish.' };
  }
  if (session?.outputs?.[OutputKey.COMMUNICATION_SCORES]) {
    return {
      allowed: false,
      reason: 'This session has already been marked; its communication marks were made against the current rubric.',
    };
  }
  return { allowed: true, reason: null };
}

/** A session from before the choice existed is marked against whatever is latest. */
export function describeSessionRubric(session) {
  const number = session?.communicationRubric?.versionNumber;
  return Number.isInteger(number) ? `Version ${number}` : 'Latest version';
}

export function describeCommunicationRubricChanged(session) {
  const isLong =
    session?.workflow === Workflow.LONG ||
    (Array.isArray(session?.outputs?.videoClips) && session.outputs.videoClips.length > 0);
  return isLong
    ? 'Communication rubric changed. Clips assessed from now on use it.'
    : 'Communication rubric changed. The next run of this session uses it.';
}
