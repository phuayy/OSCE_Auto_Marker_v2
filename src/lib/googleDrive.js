// Google Drive import, browser side: what a pasted link names, and how a Drive
// file travels through the upload flow (pure; no DOM).
//
// The server never fetches the link a user pastes: it reads the id out of it
// and calls the one Drive API host with that id. `parseDriveReference` is the
// twin of app/domain/drive_reference.py, and both are pinned to
// test/fixtures/drive_references.json.
import { lookupTable } from './lookupTable.js';

export const DRIVE_KIND = Object.freeze({ FILE: 'file', FOLDER: 'folder', UNKNOWN: 'unknown' });

const DRIVE_ID = /^[A-Za-z0-9_-]{10,200}$/;
const DRIVE_HOSTS = new Set(['drive.google.com', 'docs.google.com']);

const checked = (id, kind) => (typeof id === 'string' && DRIVE_ID.test(id) ? { id, kind } : null);

/** `{id, kind}` for a Drive file/folder link or a bare id; `null` for anything else. */
export function parseDriveReference(text) {
  const cleaned = String(text ?? '').trim();
  if (!cleaned) return null;
  if (!cleaned.includes('://')) return checked(cleaned, DRIVE_KIND.UNKNOWN);
  let url;
  try {
    url = new URL(cleaned);
  } catch {
    return null;
  }
  if (url.protocol !== 'https:' || !DRIVE_HOSTS.has(url.hostname.toLowerCase())) return null;
  const segments = url.pathname.split('/').filter(Boolean);
  const queryId = url.searchParams.get('id');
  if (segments[0] === 'file' && segments.includes('d')) {
    return checked(segments[segments.indexOf('d') + 1], DRIVE_KIND.FILE);
  }
  if (segments[0] === 'drive' && segments.includes('folders')) {
    return checked(segments[segments.indexOf('folders') + 1], DRIVE_KIND.FOLDER);
  }
  if (segments.length === 1 && segments[0] === 'folderview') return checked(queryId, DRIVE_KIND.FOLDER);
  if (segments.length === 1 && (segments[0] === 'open' || segments[0] === 'uc')) return checked(queryId, DRIVE_KIND.FILE);
  return null;
}

// Drive often reports a recording as application/octet-stream; the upload
// declares a video/* type, so it is read from the extension instead.
const MIME_BY_EXTENSION = lookupTable({
  '.mp4': 'video/mp4',
  '.m4v': 'video/mp4',
  '.mov': 'video/quicktime',
  '.mkv': 'video/x-matroska',
  '.webm': 'video/webm',
  '.avi': 'video/x-msvideo',
});

function declaredType(name, mimeType) {
  if (typeof mimeType === 'string' && mimeType.startsWith('video/')) return mimeType;
  const dot = String(name || '').lastIndexOf('.');
  const extension = dot > 0 ? String(name).slice(dot).toLowerCase() : '';
  return MIME_BY_EXTENSION[extension] || 'video/mp4';
}

/**
 * A Drive file shaped like the `File` the upload form and the batch list read
 * (`name`, `size`, `type`), plus `drive` — what `submitUpload` needs to have
 * the server fetch it — and Drive's own `sha256`, declared at initiate so the
 * assembly verifies the bytes end to end. `getAccessToken` is asked at
 * submission time, so a recording queued an hour ago still gets a live token.
 */
export function driveUploadFile(item, getAccessToken) {
  return {
    name: item.name,
    size: item.sizeBytes,
    type: declaredType(item.name, item.mimeType),
    sha256: item.sha256 || null,
    drive: { fileId: item.driveFileId, getAccessToken },
  };
}

export function isDriveFile(file) {
  return Boolean(file && typeof file === 'object' && file.drive && typeof file.drive.fileId === 'string');
}

/** Split `POST /api/uploads/drive/resolve`'s files into what can be picked and what cannot (with why). */
export function importableDriveFiles(files) {
  const importable = [];
  const skipped = [];
  for (const item of Array.isArray(files) ? files : []) {
    if (item?.acceptable) importable.push(item);
    else if (item) skipped.push({ name: item.name, reason: item.reason || 'Cannot be imported.' });
  }
  return { importable, skipped };
}

export const DRIVE_RESOLVE_ENDPOINT = '/api/uploads/drive/resolve';

/**
 * Ask the server what each reference (a pasted link, or an id the Picker
 * returned) names, and merge the answers: the files that can be imported (each
 * once) and the ones that cannot, with why. `folder` is the first folder named.
 */
export async function resolveDriveReferences({ apiJson, references, accessToken }) {
  let folder = null;
  const seen = new Set();
  const files = [];
  for (const reference of references) {
    const answer = await apiJson(DRIVE_RESOLVE_ENDPOINT, {
      method: 'POST',
      json: { reference, accessToken },
      fallbackMessage: 'Could not read that Google Drive link.',
    });
    folder = folder || answer?.folder || null;
    for (const item of answer?.files || []) {
      if (!item || seen.has(item.driveFileId)) continue;
      seen.add(item.driveFileId);
      files.push(item);
    }
  }
  return { folder, ...importableDriveFiles(files) };
}
