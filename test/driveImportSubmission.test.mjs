// submitUpload when the video is a Drive file: the browser sends only the
// case study, then asks the server to fetch the video and complete the upload
// itself, and follows the server's progress until the upload is assembling.
import assert from 'node:assert/strict';
import { test } from 'node:test';

import { driveUploadFile } from '../src/lib/googleDrive.js';
import { UPLOAD_PHASE } from '../src/lib/uploadTracking.js';
import { submitUpload } from '../src/lib/uploadSubmission.js';

const DRIVE_ID = '1AbCdEfGhIjKlMnOpQrStUvWxYz_-012';
const caseStudy = { name: 'c.pdf', type: '', size: 40 };

function harness(statuses) {
  const calls = [];
  const bodies = {};
  const tracker = {
    begin: (...a) => calls.push(['begin', ...a]),
    reportProgress: (...a) => calls.push(['progress', ...a]),
    setPhase: (...a) => calls.push(['phase', ...a]),
    note: (...a) => calls.push(['note', ...a]),
    forget: (...a) => calls.push(['forget', ...a]),
  };
  const queue = [...statuses];
  const api = {
    apiJson: async (url, options = {}) => {
      calls.push(['api', url, options.method || 'GET']);
      bodies[url] = options.json;
      if (url === '/api/uploads/initiate') {
        return {
          uploadId: 'u1',
          session: { id: 's1' },
          fileUploads: [
            { kind: 'video', fileId: 'fv', strategy: 'local_multipart', partUrlTemplate: '/p/{partNumber}', partSizeBytes: 50 },
            { kind: 'caseStudy', fileId: 'fc', strategy: 'local_multipart', partUrlTemplate: '/p/{partNumber}', partSizeBytes: 50 },
          ],
        };
      }
      if (url === '/api/uploads/u1/files/fv/import') return { upload: queue[0] };
      if (url === '/api/uploads/u1') return { upload: queue.length > 1 ? queue.shift() : queue[0] };
      return {};
    },
  };
  const transfers = [];
  const transports = {
    uploadParts: async (args) => {
      transfers.push(args.file);
      args.onProgress(args.file.size);
    },
    recordedPartNumbers: () => new Set(),
    uploadFileToResumableSession: async () => {
      throw new Error('not used');
    },
  };
  return { calls, bodies, tracker, api, transports, transfers };
}

const upload = (status, uploadedBytes, importState, error = null) => ({
  status,
  files: [
    { fileId: 'fv', kind: 'video', sizeBytes: 1000, uploadedBytes, import: { status: importState, error } },
    { fileId: 'fc', kind: 'caseStudy', sizeBytes: 40, uploadedBytes: 40, import: null },
  ],
});

function driveVideo(tokens = ['tok-1']) {
  const queue = [...tokens];
  return driveUploadFile(
    { driveFileId: DRIVE_ID, name: 'station.mp4', mimeType: 'video/mp4', sizeBytes: 1000, sha256: 'cd'.repeat(32) },
    async () => queue.shift() ?? 'tok-last',
  );
}

const run = (h, video) =>
  submitUpload({
    request: { workflow: 'standard', autoProcess: true },
    files: { videos: [video], caseStudy },
    tracker: h.tracker,
    api: h.api,
    transports: h.transports,
    wait: async () => {},
  });

test('the browser sends the case study only, then the server imports and completes', async () => {
  const h = harness([
    upload('uploading', 0, 'running'),
    upload('uploading', 500, 'running'),
    upload('assembling', 1000, 'succeeded'),
  ]);

  const result = await run(h, driveVideo());

  assert.deepEqual(result, { sessionId: 's1', uploadId: 'u1', session: { id: 's1' } });
  assert.deepEqual(h.transfers, [caseStudy]);
  const initiate = h.bodies['/api/uploads/initiate'];
  assert.deepEqual(initiate.files[0], {
    kind: 'video',
    originalName: 'station.mp4',
    mimeType: 'video/mp4',
    sizeBytes: 1000,
    // Drive's own checksum, so assembly verifies the bytes end to end.
    sha256: 'cd'.repeat(32),
  });
  assert.deepEqual(h.bodies['/api/uploads/u1/files/fv/import'], {
    driveFileId: DRIVE_ID,
    accessToken: 'tok-1',
    complete: true,
  });
  // The server completes; the browser never calls /complete itself.
  assert.equal(h.calls.some(([kind, url]) => kind === 'api' && url.endsWith('/complete')), false);
  // The server's byte count drives the gauge (case study + video so far).
  assert.ok(h.calls.some((c) => c[0] === 'progress' && c[2] === 540));
  assert.deepEqual(h.calls.slice(-2), [['phase', 's1', UPLOAD_PHASE.DONE], ['forget', 's1']]);
  assert.ok(h.calls.some((c) => c[0] === 'note' && /Google Drive/.test(c[2])));
});

test('a failed import ends the submission with the server reason', async () => {
  const h = harness([upload('uploading', 0, 'running'), upload('uploading', 200, 'failed', 'Google Drive refused access.')]);

  await assert.rejects(run(h, driveVideo()), /Google Drive refused access/);
  assert.equal(h.calls.some((c) => c[0] === 'phase' && c[2] === UPLOAD_PHASE.DONE), false);
});

test('an upload the server failed during assembly is a failure too', async () => {
  const h = harness([upload('uploading', 0, 'running'), { ...upload('failed', 1000, 'succeeded'), error: 'Bad video.' }]);

  await assert.rejects(run(h, driveVideo()), /Bad video|could not be completed/);
});

test('a file chosen from the computer still goes the usual way', async () => {
  const h = harness([]);
  const video = { name: 'v.mp4', type: 'video/mp4', size: 100 };

  await run(h, video);

  assert.deepEqual(h.transfers, [video, caseStudy]);
  assert.equal(h.calls.some(([kind, url]) => kind === 'api' && url.endsWith('/import')), false);
  assert.equal('sha256' in h.bodies['/api/uploads/initiate'].files[0], false);
});
