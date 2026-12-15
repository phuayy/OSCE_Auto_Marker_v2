// What the workspace's "Re-detect" tab sends, allows and says.
//
// Re-detecting splits a long recording again with new detection settings
// (`POST /sessions/{id}/redetect`): the settings are the upload form's own
// (lib/detectionSettings.js), so the request is that module's `buildDetectionRequest` and
// nothing here re-states a rule about them. The server refuses what it must
// (not a long recording, in flight, an export running); this only keeps the
// button from offering what it would refuse.
//
// Pure: no React, no fetch (see test/redetectAction.test.mjs).

export const REDETECT_QUEUED_NOTICE =
  'Re-detect queued: this recording will be split again. Exported clips and finished clip assessments are kept; track its stage on the session card.';

export function redetectEndpoint(sessionId) {
  return `/api/sessions/${encodeURIComponent(sessionId)}/redetect`;
}

/** `{ allowed, reason }` for the person looking at the tab. */
export function redetectAvailability({ mayMutate, exportRunning }) {
  if (!mayMutate) {
    return { allowed: false, reason: 'Only the recording’s creator or an administrator can re-detect it.' };
  }
  if (exportRunning) {
    return { allowed: false, reason: 'Clips are being exported; wait for the export to finish.' };
  }
  return { allowed: true, reason: null };
}
