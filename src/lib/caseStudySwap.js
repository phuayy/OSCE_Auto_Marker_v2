// When a session's case study (the content-marking rubric PDF) may be swapped,
// and what the swap sends and says.
//
// The server is the authority (`ensure_case_study_replaceable` in
// app/domain/case_study.py, re-checked on the fresh row); this mirrors it,
// refusal for refusal and in the same order, so the button is never offered
// for a swap the route would refuse and the reason shown is the server's own.
//
// Pure: no React, no fetch (see test/caseStudySwap.test.mjs).

import { IN_FLIGHT_STATUSES, OutputKey, Workflow } from './enums.js';

/** The multipart field `PUT /sessions/{id}/case-study` reads the PDF from. */
const CASE_STUDY_FIELD = 'caseStudy';

export function caseStudyEndpoint(sessionId) {
  return `/api/sessions/${encodeURIComponent(sessionId)}/case-study`;
}

export function buildCaseStudyForm(file) {
  const form = new FormData();
  form.append(CASE_STUDY_FIELD, file);
  return form;
}

/** `{ allowed: true, reason: null }`, or `{ allowed: false, reason }` in the server's words. */
export function caseStudySwapAvailability(session) {
  if (session?.parentSessionId) {
    return { allowed: false, reason: 'Change the case study on the recording it was cut from.' };
  }
  if (IN_FLIGHT_STATUSES.has(String(session?.status || '').toLowerCase())) {
    return { allowed: false, reason: 'This session is being processed; wait for it to finish.' };
  }
  if (session?.outputs?.[OutputKey.SCORES]) {
    return {
      allowed: false,
      reason: 'This session has already been marked; its marks were made against the current case study.',
    };
  }
  return { allowed: true, reason: null };
}

/** The confirmation after a swap: a long recording's clips take it as they are assessed, a standard session's next run does. */
export function describeCaseStudySwapped(session) {
  const isLong =
    session?.workflow === Workflow.LONG ||
    (Array.isArray(session?.outputs?.videoClips) && session.outputs.videoClips.length > 0);
  return isLong
    ? 'Case study replaced. Clips assessed from now on use the new case study.'
    : 'Case study replaced. The next run of this session uses the new case study.';
}
