// Display formatting shared by the dashboard and the session workspace.
//
// Pure and side-effect free: the same second renders the same string whether
// it is a session card's runtime, a timeline separator's tooltip or a score
// sheet's evidence timestamp. Lifted out of the dashboard component so the
// workspace chunk can use them without importing it.

export function prettySpeaker(rawSpeaker) {
  if (!rawSpeaker) {
    return 'Speaker';
  }

  return rawSpeaker
    .toString()
    .replace(/_/g, ' ')
    .replace(/\b\w/g, (letter) => letter.toUpperCase());
}

export function clampNumber(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

export function formatRuntime(secondsInput) {
  const totalSeconds = Math.max(0, Math.floor(Number(secondsInput) || 0));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = totalSeconds % 60;

  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`;
  }

  return `${minutes}:${String(seconds).padStart(2, '0')}`;
}

// [H:]MM:SS[.fraction]: a leading field of one to three digits, later fields
// 00-59, and no match that starts or ends against a digit or a colon. The same
// expression is EVIDENCE_TIMESTAMP_PATTERN in fastapi_backend/app/core/scorer_utils.py;
// both are pinned to test/fixtures/evidence_timestamps.json.
const EVIDENCE_TIMESTAMP_PATTERN =
  /(?:^|[^\d:])(?:(\d{1,3}):([0-5]\d):([0-5]\d)|(\d{1,3}):([0-5]\d))(?:[.,](\d+))?(?![\d:])/;

export function parseEvidenceTimestamp(value) {
  if (typeof value === 'number' && Number.isFinite(value)) {
    return value;
  }

  const match = String(value || '').match(EVIDENCE_TIMESTAMP_PATTERN);
  if (!match) {
    return null;
  }

  const [, hours, minutes, seconds, shortMinutes, shortSeconds, fraction] = match;
  const whole =
    hours === undefined
      ? Number(shortMinutes) * 60 + Number(shortSeconds)
      : Number(hours) * 3600 + Number(minutes) * 60 + Number(seconds);
  return whole + Number(`0.${fraction ?? '0'}`);
}

export function formatMetricValue(value, digits = 2) {
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) {
    return '—';
  }

  const rounded = Number(numeric.toFixed(Math.max(0, digits)));
  return rounded.toString();
}
