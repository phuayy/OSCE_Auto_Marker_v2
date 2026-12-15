// The browser's half of Drive import: reading a pasted link (pinned to the
// server's parser through a shared fixture), turning a Drive file into
// something the upload flow can carry, and which listed files can be picked.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

import {
  DRIVE_KIND,
  driveUploadFile,
  importableDriveFiles,
  isDriveFile,
  parseDriveReference,
} from '../src/lib/googleDrive.js';

const fixture = JSON.parse(readFileSync(new URL('./fixtures/drive_references.json', import.meta.url), 'utf8'));

test('every valid link in the shared fixture names the same id and kind as on the server', () => {
  for (const { text, id, kind } of fixture.valid) {
    assert.deepEqual(parseDriveReference(text), { id, kind }, text);
  }
});

test('every invalid link in the shared fixture is refused', () => {
  for (const text of fixture.invalid) {
    assert.equal(parseDriveReference(text), null, text);
  }
});

test('the kinds are the three the server knows', () => {
  assert.deepEqual(Object.values(DRIVE_KIND).sort(), ['file', 'folder', 'unknown']);
});

const listed = {
  driveFileId: '1AbCdEfGhIjKlMnOpQrStUvWxYz_-012',
  name: 'station-3.MOV',
  mimeType: 'video/quicktime',
  sizeBytes: 123456,
  sha256: 'ab'.repeat(32),
  acceptable: true,
  reason: null,
};

test('a Drive file carries what the form and the batch list read from a File', () => {
  const getAccessToken = async () => 'token';
  const file = driveUploadFile(listed, getAccessToken);

  assert.equal(file.name, 'station-3.MOV');
  assert.equal(file.size, 123456);
  assert.equal(file.type, 'video/quicktime');
  assert.equal(file.sha256, 'ab'.repeat(32));
  assert.equal(file.drive.fileId, listed.driveFileId);
  assert.equal(file.drive.getAccessToken, getAccessToken);
  assert.equal(isDriveFile(file), true);
  assert.equal(isDriveFile({ name: 'x.mp4', size: 1 }), false);
  assert.equal(isDriveFile(null), false);
});

test('a Drive type that is not video/* is declared by its extension instead', () => {
  const file = driveUploadFile({ ...listed, name: 'a.mkv', mimeType: 'application/octet-stream' }, async () => 't');
  assert.equal(file.type, 'video/x-matroska');
  const unknown = driveUploadFile({ ...listed, name: 'a.mp4', mimeType: '' }, async () => 't');
  assert.equal(unknown.type, 'video/mp4');
});

test('only acceptable files are offered, and each refusal keeps its reason', () => {
  const result = importableDriveFiles([
    listed,
    { ...listed, driveFileId: 'B'.repeat(20), name: 'guide.pdf', acceptable: false, reason: 'Not a video file.' },
  ]);
  assert.deepEqual(result.importable.map((item) => item.name), ['station-3.MOV']);
  assert.deepEqual(result.skipped, [{ name: 'guide.pdf', reason: 'Not a video file.' }]);
});

test('resolving several references asks the server for each and merges the answers once per file', async () => {
  const { resolveDriveReferences } = await import('../src/lib/googleDrive.js');
  const asked = [];
  const answers = {
    A: { folder: { id: 'F'.repeat(20), name: 'Day 1' }, files: [listed, { ...listed, driveFileId: 'C'.repeat(20), name: 'x.pdf', acceptable: false, reason: 'Not a video file.' }] },
    B: { folder: null, files: [listed] },
  };
  const apiJson = async (url, options) => {
    asked.push([url, options.method, options.json]);
    return answers[options.json.reference];
  };

  const result = await resolveDriveReferences({ apiJson, references: ['A', 'B'], accessToken: 'tok' });

  assert.deepEqual(asked, [
    ['/api/uploads/drive/resolve', 'POST', { reference: 'A', accessToken: 'tok' }],
    ['/api/uploads/drive/resolve', 'POST', { reference: 'B', accessToken: 'tok' }],
  ]);
  assert.equal(result.folder.name, 'Day 1');
  assert.deepEqual(result.importable.map((item) => item.driveFileId), [listed.driveFileId]);
  assert.deepEqual(result.skipped, [{ name: 'x.pdf', reason: 'Not a video file.' }]);
});
