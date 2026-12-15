import { StitchMethod } from './enums.js';
import { formatRuntime } from './format.js';
import { lookupTable } from './lookupTable.js';

// What a joined upload says about itself, in words.
//
// The server records how several recordings became one video on
// `files.video.stitch`. This is the one place that turns it into the line the
// workspace shows, so the wording for a copy join and a re-encode cannot
// drift. A session that was never joined has no record and gets null; a record
// this build cannot read (unknown method) is treated as no record rather than
// guessed at.

// How the join was made, as the tail of the headline.
const METHOD_WORDING = lookupTable({
  [StitchMethod.COPY]: 'without re-encoding',
  [StitchMethod.REENCODE]: 'by re-encoding them to one format',
});

// The server's reasons are verbatim, but one runaway list must not fill the page.
export const MAX_REASONS_SHOWN = 5;

function describePart(part, index) {
  const name = String(part?.originalName || '').trim() || `Recording ${index + 1}`;
  return { name, startsAt: formatRuntime(part?.offsetSeconds) };
}

/**
 * `{ headline, detail, parts }` for `files.video.stitch`, or null for a session
 * that was not joined. `detail` is the server's reasons (a copy join has none);
 * `parts` lists each recording with where it starts in the joined video.
 */
export function describeStitch(stitch) {
  const wording = stitch && typeof stitch === 'object' ? METHOD_WORDING[stitch.method] : undefined;
  if (!wording) return null;
  const parts = Array.isArray(stitch.parts) ? stitch.parts.map(describePart) : [];
  const reasons = Array.isArray(stitch.reasons)
    ? stitch.reasons.map((reason) => String(reason || '').trim()).filter(Boolean)
    : [];
  const count = parts.length;
  const subject = count > 0 ? `${count} ${count === 1 ? 'recording' : 'recordings'}` : 'several recordings';
  return {
    headline: `Joined from ${subject} ${wording}.`,
    detail: reasons.slice(0, MAX_REASONS_SHOWN),
    parts,
  };
}
