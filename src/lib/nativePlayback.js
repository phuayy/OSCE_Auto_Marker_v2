// Whether THIS browser can decode a recording the server had to convert for
// other browsers. The server records the original's RFC 6381 type
// (`media.mimeType`); the viewer's own browser is the only judge of it (Safari
// plays HEVC, Chrome and Edge do with a hardware decoder).
//
// `canPlayType` rather than MediaCapabilities: it is synchronous, so a card can
// decide while rendering, and "can it play" needs no smoothness or power answer.
// With a full codecs string browsers answer "probably" or "", so only
// "probably" counts.

let probe;

/** The default capability: a <video> element's `canPlayType`, or "" with no DOM. */
export function browserCanPlayType(type) {
  if (probe === undefined) {
    probe = typeof document === 'undefined' ? null : document.createElement('video');
  }
  return probe ? probe.canPlayType(type) : '';
}

export function playsNatively(mimeType, canPlayType = browserCanPlayType) {
  if (!mimeType) return false;
  try {
    return canPlayType(mimeType) === 'probably';
  } catch {
    return false;
  }
}
