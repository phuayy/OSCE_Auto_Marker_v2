// The transport half of starting an assessment: reserve a session, send the
// video and the case study, tell the server it is complete.
//
// Everything React — the open workspace, the notice banner, the session index —
// stays with the dashboard and reaches this module only through
// `onSessionCreated`. Everything it talks to is injected (`api`, `transports`,
// `tracker`), and it keeps no state of its own, so a batch can run one
// submission per recording at the same time without them sharing anything but
// what the caller hands each of them.
//
// Failure is the caller's to record: this function throws and leaves the track
// as it was, and the caller — which learns the session id through
// `onSessionCreated` — marks it with `tracker.fail`.
import { ApiError, ERROR_KIND } from './apiFetch.js';
import { DriveImportStatus, UploadStatus } from './enums.js';
import { isDriveFile } from './googleDrive.js';
import { DEFAULT_PART_CONCURRENCY } from './partUpload.js';
import { UPLOAD_PHASE } from './uploadTracking.js';

// The backend picks the transport at initiate: parts relayed through this API
// on a local deployment, straight at the bucket on a cloud one.
async function sendFile({ file, plan, onProgress, completedParts, api, transports, concurrency, signal }) {
  if (plan.strategy === 'gcs_resumable') {
    return transports.uploadFileToResumableSession(file, plan, onProgress, { signal });
  }
  if (plan.strategy !== 'local_multipart') {
    throw new Error(`Unsupported upload strategy: ${plan.strategy || 'unknown'}.`);
  }
  if (!plan.partUrlTemplate) {
    throw new Error('Upload plan did not include a part URL template.');
  }
  const partSize = Number(plan.partSizeBytes || 0);
  if (!Number.isFinite(partSize) || partSize <= 0) {
    throw new Error('Upload plan did not include a valid part size.');
  }

  // Parts go through the same door as every other API call: a 502 from the
  // proxy or a dropped socket is retried with jitter instead of ending the
  // transfer, and storing a part is idempotent on the server, so a retry of a
  // part whose response was lost is safe. Several parts are in flight at once —
  // the server serialises them per upload, so none can be lost.
  return transports.uploadParts({
    file,
    partSize,
    completedParts,
    concurrency,
    putPart: (partNumber, chunk) =>
      api.apiJson(plan.partUrlTemplate.replace('{partNumber}', String(partNumber)), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/octet-stream' },
        body: chunk,
        idempotent: true,
        fallbackMessage: `Upload part ${partNumber} failed.`,
      }),
    onProgress: (uploadedBytes) => onProgress?.(uploadedBytes, file.size, plan),
  });
}

// One transfer of one file, resumed once from the server's own ledger if it
// breaks. `GET /uploads/{id}` says exactly which parts arrived, so an outage in
// the middle of a 2 GB video costs the parts in flight, not the file. A 4xx is
// the server refusing the request itself and is not retried.
async function sendFileWithResume({ uploadId, sessionId, tracker, ...transfer }) {
  const { file, plan, api, transports } = transfer;
  try {
    return await sendFile(transfer);
  } catch (error) {
    const refused = error instanceof ApiError && (error.kind === ERROR_KIND.CLIENT || error.kind === ERROR_KIND.ABORT);
    if (refused || plan.strategy !== 'local_multipart') {
      throw error;
    }
    // Recorded on the track, not in overlay state: the user may well have
    // dismissed the overlay, and the note has to reach the session card too.
    tracker.note(sessionId, 'Connection interrupted — resuming from the last saved part.');
    const status = await api.apiJson(`/api/uploads/${uploadId}`, {
      fallbackMessage: 'Could not read the upload status to resume.',
    });
    return sendFile({
      ...transfer,
      completedParts: transports.recordedPartNumbers(status, plan.fileId),
      file,
      plan,
    });
  }
}

// How often the server's own progress is read while it fetches from Drive.
export const DRIVE_IMPORT_POLL_MS = 2000;

const defaultWait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Have the server fetch the video from Google Drive and complete the upload
 * itself, then follow its progress (`files[].uploadedBytes`, `files[].import`)
 * until the upload is assembling. The browser can close at any point after
 * the import was accepted: the server finishes on its own.
 */
async function importFromDrive({ uploadId, sessionId, file, plan, bytesBefore, api, tracker, wait, unfinished }) {
  tracker.note(sessionId, 'Google Drive is sending the video straight to the server.');
  const accessToken = await file.drive.getAccessToken();
  await api.apiJson(`/api/uploads/${uploadId}/files/${plan.fileId}/import`, {
    method: 'POST',
    json: { driveFileId: file.drive.fileId, accessToken, complete: true },
    idempotent: true,
    fallbackMessage: 'Could not start the Google Drive import.',
  });
  // The server's to finish from here, signed in or not.
  unfinished.reservation = null;
  for (;;) {
    const { upload } = await api.apiJson(`/api/uploads/${uploadId}`, {
      fallbackMessage: 'Could not read the Google Drive import progress.',
    });
    const record = (upload?.files || []).find((item) => item.fileId === plan.fileId) || {};
    const state = record.import?.status;
    if (state === DriveImportStatus.FAILED) {
      throw new Error(record.import?.error || 'The import from Google Drive failed.');
    }
    if (upload?.status === UploadStatus.FAILED || upload?.status === UploadStatus.ABORTED || upload?.status === UploadStatus.EXPIRED) {
      throw new Error(upload.error || 'The upload could not be completed.');
    }
    if (upload?.status === UploadStatus.ASSEMBLING || upload?.status === UploadStatus.COMMITTED) return;
    tracker.reportProgress(sessionId, bytesBefore + Number(record.uploadedBytes || 0), 'video from Google Drive');
    await wait(DRIVE_IMPORT_POLL_MS);
  }
}

/**
 * Run one upload from reservation to commit.
 *
 * `request` is the body of `POST /api/uploads/initiate` (everything but the
 * file list, which is derived from `files`). `onSessionCreated(session)` runs
 * once the server has reserved the session and the transfer is tracked, before
 * the first byte is sent. Resolves `{ sessionId, uploadId, session }` after
 * `complete` succeeds and the track has been handed back to the server's own
 * status; rejects with the first failure that survives the one resume.
 *
 * `initiateHeaders` are extra headers for the initiate call only; a batch
 * upload sends `X-Upload-Batch` through it (see lib/batchUpload.js).
 *
 * `signal` is the sign-in the upload belongs to (`signInSignal()`): once it
 * fires nothing more is sent, so no request goes out as the next account. On a
 * sign-out the unfinished upload is then discarded with the token being signed
 * out; after an expiry there is none left, and the server's sweep reclaims it.
 */
export async function submitUpload({ api, signal, ...options }) {
  // `reservation` is the answer to the initiate, awaited or not, until the upload is done with.
  const unfinished = { reservation: null };
  const discard = async ({ headers }) => {
    const uploadId = (await unfinished.reservation)?.uploadId;
    if (!uploadId) return;
    await api.apiJson(`/api/uploads/${uploadId}`, { method: 'DELETE', headers, fallbackMessage: 'Could not discard the upload.' });
  };
  const onSignInEnded = () => signal.reason.pending?.push(discard(signal.reason).catch(() => {}));
  signal?.addEventListener('abort', onSignInEnded, { once: true });
  try {
    return await runUpload({
      ...options,
      api: { apiJson: (url, init) => api.apiJson(url, { signal, ...init }) },
      signal,
      unfinished,
    });
  } finally {
    signal?.removeEventListener('abort', onSignInEnded);
  }
}

function stopIfAborted(signal) {
  if (signal?.aborted) throw new ApiError('The request was cancelled.', { kind: ERROR_KIND.ABORT });
}

async function runUpload({
  request,
  files,
  tracker,
  api,
  transports,
  onSessionCreated,
  concurrency = DEFAULT_PART_CONCURRENCY,
  initiateHeaders,
  wait = defaultWait,
  signal,
  unfinished,
}) {
  const { videos, caseStudy } = files;
  if (!Array.isArray(videos) || videos.length === 0) {
    throw new Error('Choose at least one recording to upload.');
  }
  // A Drive file is fetched by the server straight into one upload slot; the
  // join of several parts is a browser-side transfer of local files.
  const fromDrive = videos.some(isDriveFile);
  if (fromDrive && videos.length > 1) {
    throw new Error('A Google Drive recording cannot be joined with others.');
  }
  const [video] = videos;
  const totalBytes = videos.reduce((sum, item) => sum + item.size, 0) + caseStudy.size;
  stopIfAborted(signal);
  unfinished.reservation = api.apiJson('/api/uploads/initiate', {
    method: 'POST',
    // Never cut off: the server reserves the session either way, and only the
    // answer says what to discard.
    signal: undefined,
    headers: initiateHeaders,
    fallbackMessage: 'Async upload initiation failed.',
    json: {
      ...request,
      files: [
        // The order of the video entries is the order they are joined in.
        ...videos.map((item) => ({
          kind: 'video',
          originalName: item.name,
          mimeType: item.type || 'video/mp4',
          sizeBytes: item.size,
          // Drive's own checksum: assembly then verifies the bytes end to end.
          ...(fromDrive && item.sha256 ? { sha256: item.sha256 } : {}),
        })),
        {
          kind: 'caseStudy',
          originalName: caseStudy.name,
          mimeType: caseStudy.type || 'application/pdf',
          sizeBytes: caseStudy.size,
        },
      ],
    },
  });
  const initiateBody = await unfinished.reservation;
  stopIfAborted(signal);

  const session = initiateBody.session;
  const sessionId = session?.id;
  if (!sessionId) {
    throw new Error('Async upload initiation did not return a session.');
  }
  const { uploadId } = initiateBody;

  const filePlans = initiateBody.fileUploads || [];
  // One plan per file in the order they were sent, so the n-th video plan is
  // the n-th recording.
  const videoPlans = filePlans.filter((item) => item.kind === 'video');
  const caseStudyPlan = filePlans.find((item) => item.kind === 'caseStudy');
  if (videoPlans.length !== videos.length || !caseStudyPlan) {
    throw new Error('Async upload initiation did not return both file upload plans.');
  }

  // The session now exists server-side (status `waiting_for_upload`), so it can
  // carry the transfer's progress on its own card. Open the track before the
  // first byte, then let the caller pull the session into its list right away.
  tracker.begin(sessionId, totalBytes, { uploadId });
  onSessionCreated?.(session);

  // Every file is one transfer as far as the user is concerned, so progress is
  // reported against their combined size rather than restarting at 0% for each.
  let bytesFromCompletedFiles = 0;
  const onProgress = (uploadedBytes, _totalBytes, plan) => {
    const position = videoPlans.indexOf(plan) + 1;
    const label =
      plan.kind === 'caseStudy' ? 'case study' : videos.length > 1 ? `recording ${position} of ${videos.length}` : 'video';
    tracker.reportProgress(sessionId, bytesFromCompletedFiles + uploadedBytes, label);
  };
  const shared = { uploadId, sessionId, tracker, api, transports, concurrency, onProgress, signal };

  if (fromDrive) {
    // The case study first: the server completes the upload the moment the
    // video lands, and `complete` needs every file present.
    await sendFileWithResume({ ...shared, file: caseStudy, plan: caseStudyPlan });
    await importFromDrive({
      uploadId,
      sessionId,
      file: video,
      plan: videoPlans[0],
      bytesBefore: caseStudy.size,
      api,
      tracker,
      wait,
      unfinished,
    });
    tracker.setPhase(sessionId, UPLOAD_PHASE.DONE);
    tracker.forget(sessionId);
    return { sessionId, uploadId, session };
  }

  for (const [index, file] of videos.entries()) {
    await sendFileWithResume({ ...shared, file, plan: videoPlans[index] });
    bytesFromCompletedFiles += file.size;
  }
  await sendFileWithResume({ ...shared, file: caseStudy, plan: caseStudyPlan });

  tracker.setPhase(sessionId, UPLOAD_PHASE.FINALIZING);
  // `complete` is idempotent on the server (a repeat returns the same
  // assembling/committed record), so a lost response is safe to retry.
  await api.apiJson(`/api/uploads/${uploadId}/complete`, {
    method: 'POST',
    json: { autoProcess: true },
    idempotent: true,
    fallbackMessage: 'Upload finalization failed.',
  });
  // The server's status now describes the session better than this tab can, so
  // the client-side track stands down and the server-derived stage takes over.
  tracker.setPhase(sessionId, UPLOAD_PHASE.DONE);
  tracker.forget(sessionId);

  return { sessionId, uploadId, session };
}
