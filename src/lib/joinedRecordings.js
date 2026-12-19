// Joining several recordings into one session: the ordered list the upload
// form edits before anything is sent.
//
// Pure and dependency-free like lib/batchUpload.js, which decides what a
// recording is (`recordingProblem`) and when two picks are the same file
// (`sameFile`); this module only owns what is new — the order. The order in
// the list IS the join order: it is the order of the `video` entries
// `submitUpload` sends, and the server concatenates in it.
import { recordingProblem, sameFile } from './batchUpload.js';
import { formatRuntime } from './format.js';

// What the server accepts when `GET /api/uploads/limits` does not say
// (an older server): keep in step with MAX_STITCH_PARTS in domain/stitching.py.
export const DEFAULT_MAX_STITCH_PARTS = 20;
export const MIN_STITCH_PARTS = 2;

const byFileName = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });

export function maxStitchParts(limits) {
  return limits?.maxStitchParts || DEFAULT_MAX_STITCH_PARTS;
}

/**
 * Append picked files to `existing` parts, `{ id, file }` each. Files added
 * together are put in natural file-name order (`part2` before `part10`, which
 * is how a camera numbers its splits) after the parts already in the list, so
 * a second drop never reshuffles what the user has arranged. Returns
 * `{ items, rejected, nextSerial }`, `rejected` being `{ name, reason }` for an
 * unacceptable recording or one already in the list.
 *
 * Ids are `part-<serial>`, numbered from `nextSerial` (default: past the
 * highest id in the list). A caller that keeps anything by id across edits
 * passes back the `nextSerial` it was given, so an id is never reused for a
 * different file after a part is removed.
 */
export function addParts(files, limits, existing = [], { nextSerial } = {}) {
  const items = [...existing];
  const rejected = [];
  let serial =
    nextSerial ??
    items.reduce((highest, item) => Math.max(highest, Number(/^part-(\d+)$/.exec(item.id)?.[1]) || 0), 0) + 1;
  const ordered = Array.from(files || []).sort((a, b) => byFileName.compare(a.name, b.name));
  for (const file of ordered) {
    const problem =
      recordingProblem(file, limits) || (items.some((item) => sameFile(item.file, file)) ? 'Already in the list.' : null);
    if (problem) {
      rejected.push({ name: file.name, reason: problem });
      continue;
    }
    items.push({ id: `part-${serial}`, file });
    serial += 1;
  }
  return { items, rejected, nextSerial: serial };
}

/** The list with the part at `fromIndex` moved to `toIndex`; the same list when that changes nothing. */
export function movePart(list, fromIndex, toIndex) {
  const inRange = (index) => Number.isInteger(index) && index >= 0 && index < list.length;
  if (!inRange(fromIndex) || !inRange(toIndex) || fromIndex === toIndex) return list;
  const next = [...list];
  const [moved] = next.splice(fromIndex, 1);
  next.splice(toIndex, 0, moved);
  return next;
}

export function removePart(list, id) {
  return list.filter((item) => item.id !== id);
}

/** Why these parts cannot be joined yet, or `null`. */
export function joinBlockReason(list, limits) {
  const max = maxStitchParts(limits);
  if (list.length < MIN_STITCH_PARTS) return `Add at least ${MIN_STITCH_PARTS} recordings to join them.`;
  if (list.length > max) return `A joined session holds at most ${max} recordings; remove ${list.length - max}.`;
  return null;
}

/**
 * Count, total size and — only when every part's length is known — total
 * length. `infos` maps a part id to `readIsoBmffInfo`'s answer (or null).
 */
export function summarizeParts(list, infos = {}) {
  const durations = list.map((item) => infos[item.id]?.durationSeconds);
  const known = list.length > 0 && durations.every((seconds) => Number.isFinite(seconds));
  const totalBytes = list.reduce((sum, item) => sum + item.file.size, 0);
  const totalSeconds = known ? durations.reduce((sum, seconds) => sum + seconds, 0) : null;
  return { count: list.length, totalBytes, totalSeconds, durationLabel: known ? formatRuntime(totalSeconds) : null };
}

// How a part looks on screen: the first video track, rotation applied.
function appearance(info) {
  const track = info?.tracks?.find((candidate) => candidate.handler === 'vide');
  if (!track) return null;
  const rotation = track.rotation || 0;
  const turned = rotation === 90 || rotation === 270;
  const [width, height] = turned ? [track.height, track.width] : [track.width, track.height];
  return { codec: track.codec || null, frame: width && height ? `${width}x${height}` : null, rotation };
}

/**
 * An ADVISORY note when the parts visibly differ, from what the container
 * header says (`readIsoBmffInfo` answers, in join order; null when unreadable).
 * It is only a hint so the wait is no surprise: the server decides how to join
 * (domain/stitching.py compares far more, extradata included), and the result
 * is the same either way. Says nothing when it cannot tell.
 */
export function describePartDifferences(infos) {
  const seen = infos.map(appearance).filter(Boolean);
  if (seen.length < 2) return '';
  const differs = (field) => new Set(seen.map((item) => item[field])).size > 1;
  const kinds = [
    differs('codec') && 'codec',
    differs('frame') && 'frame size',
    differs('rotation') && 'rotation',
  ].filter(Boolean);
  if (kinds.length === 0) return '';
  return `These recordings differ (${kinds.join(', ')}). They will be joined by re-encoding, which takes longer.`;
}
