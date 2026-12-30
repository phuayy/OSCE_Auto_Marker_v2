from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

# [H:]MM:SS[.fraction]: a leading field of one to three digits, later fields
# 00-59, and no match that starts or ends against a digit or a colon. The same
# expression is parseEvidenceTimestamp's in src/lib/format.js; both are pinned
# to test/fixtures/evidence_timestamps.json.
EVIDENCE_TIMESTAMP_PATTERN = re.compile(
    r"(?:^|[^\d:])(?:(\d{1,3}):([0-5]\d):([0-5]\d)|(\d{1,3}):([0-5]\d))(?:[.,](\d+))?(?![\d:])"
)


def read_generic_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="latin-1", errors="ignore")


def format_timestamp_seconds(seconds: float, include_ms: bool = True) -> str:
    safe_seconds = max(0.0, float(seconds or 0.0))
    if not math.isfinite(safe_seconds):
        raise ValueError("Timestamp must be finite.")
    total_ms = int(round(safe_seconds * 1000))
    hours = total_ms // 3_600_000
    minutes = (total_ms % 3_600_000) // 60_000
    whole_seconds = (total_ms % 60_000) // 1_000
    milliseconds = total_ms % 1_000
    base = f"{hours:02d}:{minutes:02d}:{whole_seconds:02d}"
    return f"{base}.{milliseconds:03d}" if include_ms else base


def read_json_transcript_text(path: Path, *, include_ms: bool = True) -> str:
    raw_text = read_generic_text(path)
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        return raw_text
    segments = parsed.get("segments") if isinstance(parsed, dict) else None
    lines = []
    for segment in segments if isinstance(segments, list) else []:
        if not isinstance(segment, dict):
            continue
        text = str(segment.get("text", "")).strip()
        if not text:
            continue
        speaker = str(segment.get("speaker", "SPEAKER_UNKNOWN")).strip() or "SPEAKER_UNKNOWN"
        labels = []
        for key in ("start", "end"):
            label = str(segment.get(f"{key}Label") or "").strip()
            try:
                label = format_timestamp_seconds(float(segment[key]), include_ms=include_ms)
            except (KeyError, TypeError, ValueError, OverflowError):
                pass
            labels.append(label)
        start, end = labels
        timestamp = f"{start} - {end}" if start and end else start
        prefix = f"[{speaker}] {timestamp}" if timestamp else f"[{speaker}]"
        lines.append(f"{prefix}: {text}")
    return "\n".join(lines) if lines else json.dumps(parsed, indent=2, ensure_ascii=False)


def clip_text(value: str, max_chars: int, label: str) -> str:
    text = str(value or "").strip()
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}\n\n[TRUNCATED {label}: original_length={len(text)} chars, kept={max_chars}]"


def format_response_content_for_log(content: str, max_chars: int = 4000) -> str:
    text = str(content or "")
    if not text:
        return "(empty)"
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}... [truncated, total {len(text)} chars]"


def extract_primary_json_dict_from_model_output(raw_text: str) -> dict:
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("Model returned empty content.")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        raise ValueError("Top-level JSON was not an object.")
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    candidates = []
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            candidate, _end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            candidates.append(candidate)
    if not candidates:
        raise ValueError("Model output did not contain a JSON object.")
    with_criteria = [item for item in candidates if isinstance(item.get("criteria"), list)]

    def rank_key(item: dict) -> tuple[int, int]:
        criteria = item.get("criteria")
        return (len(criteria) if isinstance(criteria, list) else -1, len(json.dumps(item, ensure_ascii=False)))

    return max(with_criteria or candidates, key=rank_key)


extract_json_from_text = extract_primary_json_dict_from_model_output


def enforce_expected_criteria_array(raw_content: str, expected_len: int | None) -> None:
    if not expected_len or expected_len <= 0:
        return
    try:
        data = extract_primary_json_dict_from_model_output(raw_content)
    except ValueError:
        return
    criteria = data.get("criteria")
    if not isinstance(criteria, list):
        raise RuntimeError(
            "Model JSON had missing or non-array field 'criteria' (often a provider-side "
            "structured-output scaffolding bug). This is retryable. "
            f"response_content={format_response_content_for_log(raw_content)!r}"
        )
    if len(criteria) != expected_len:
        raise RuntimeError(
            "Model JSON had an incomplete criteria array "
            f"(expected {expected_len} items for this rubric, got {len(criteria)}). This is retryable. "
            f"response_content={format_response_content_for_log(raw_content)!r}"
        )


def safe_extract_payload(raw_text: str) -> tuple[dict, str | None]:
    try:
        return extract_json_from_text(raw_text), None
    except (ValueError, TypeError) as error:
        return {}, f"Model JSON parse error: {error}"


def evidence_timestamp_seconds(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else None
    match = EVIDENCE_TIMESTAMP_PATTERN.search(str(value or ""))
    if match is None:
        return None
    hours, minutes, seconds, short_minutes, short_seconds, fraction = match.groups()
    if hours is None:
        whole = int(short_minutes) * 60 + int(short_seconds)
    else:
        whole = int(hours) * 3600 + int(minutes) * 60 + int(seconds)
    return whole + float(f"0.{fraction or '0'}")


def normalize_timestamp(value: object) -> str | None:
    seconds = evidence_timestamp_seconds(value)
    if seconds is None:
        return None
    return format_timestamp_seconds(math.floor(seconds), include_ms=False)


def fold_criterion_label(label: object) -> str:
    """Case and whitespace do not make two criterion labels different."""
    return " ".join(str(label or "").split()).casefold()


def _criterion_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    return int(text) if text.isdigit() else None


def match_criteria_answers(
    answers: list[object],
    expected: list[tuple[int, str]],
) -> tuple[list[dict | None], list[str]]:
    """Pair each rubric criterion with the one answer that names it.

    ``expected`` is the rubric as ``(id, label)`` pairs in rubric order. An
    answer names its criterion by ``id``; its ``label``, when given, must agree
    with that criterion. An answer with no id may name it by an exact (folded)
    label instead. Position is never used: a reply in another order is matched
    the same, and an answer that names no criterion, contradicts itself, or
    names one already answered is an issue for the repair loop, never a guess.

    Returns, in rubric order, the matched answer or ``None``, and the issues.
    """
    issues: list[str] = []
    position_of_id = {cid: position for position, (cid, _label) in enumerate(expected)}
    positions_of_label: dict[str, list[int]] = {}
    for position, (_cid, label) in enumerate(expected):
        positions_of_label.setdefault(fold_criterion_label(label), []).append(position)

    claims: dict[int, list[dict]] = {}
    for number, answer in enumerate(answers, start=1):
        if not isinstance(answer, dict):
            issues.append(f"criteria item {number} must be an object.")
            continue
        raw_id = answer.get("id")
        label = str(answer.get("label") or "").strip()
        if raw_id is not None and str(raw_id).strip() != "":
            cid = _criterion_id(raw_id)
            if cid not in position_of_id:
                issues.append(
                    f"criteria item {number} has id {raw_id!r}, which is not a rubric criterion id."
                )
                continue
            position = position_of_id[cid]
            expected_label = expected[position][1]
            if label and fold_criterion_label(label) != fold_criterion_label(expected_label):
                issues.append(
                    f"criteria item {number} has id {cid} but is labelled {label!r}; "
                    f"criterion {cid} is {expected_label!r}. Give each answer the id and label "
                    "of the criterion it answers, exactly as listed."
                )
                continue
        elif label:
            matches = positions_of_label.get(fold_criterion_label(label), [])
            if len(matches) != 1:
                issues.append(
                    f"criteria item {number} has no id and its label {label!r} does not name "
                    "exactly one rubric criterion."
                )
                continue
            position = matches[0]
        else:
            issues.append(f"criteria item {number} has neither an id nor a label.")
            continue
        claims.setdefault(position, []).append(answer)

    matched: list[dict | None] = []
    for position, (cid, label) in enumerate(expected):
        found = claims.get(position, [])
        if len(found) == 1:
            matched.append(found[0])
            continue
        if found:
            issues.append(f"Criterion {cid} ({label!r}) was answered {len(found)} times; answer it exactly once.")
        else:
            issues.append(f"Criterion {cid} ({label!r}) has no answer.")
        matched.append(None)
    return matched, issues


# A cited moment may lie this far past the end of the transcript's last
# segment: the segment boundaries are the transcriber's, and a model that
# rounds "the last thing said" up by a second or two is not inventing it.
EVIDENCE_TIMESTAMP_TOLERANCE_SECONDS = 5.0


def transcript_end_seconds(path: Path | None) -> float | None:
    """When the normalised transcript at ``path`` stops: its latest segment end.

    ``None`` when the file is not a segment transcript or carries no time,
    which turns the evidence range check off rather than refusing every
    timestamp.
    """
    if path is None:
        return None
    try:
        parsed = json.loads(read_generic_text(Path(path)))
    except (OSError, ValueError):
        return None
    segments = parsed.get("segments") if isinstance(parsed, dict) else None
    latest: float | None = None
    for segment in segments if isinstance(segments, list) else []:
        if not isinstance(segment, dict):
            continue
        for key in ("end", "start"):
            value = segment.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                continue
            latest = float(value) if latest is None else max(latest, float(value))
    # All zeros is what normalisation writes for a transcript with no times.
    return latest if latest and latest > 0 else None


def evidence_timestamp_range_issue(field_name: str, timestamp: str, end_seconds: float | None) -> str | None:
    """The repair issue for a cited moment after the recording ends, or ``None``.

    The scorers are told to cite where the evidence was said; a moment the
    recording never reached is evidence the model did not read in the
    transcript, so it goes back for repair like any other invalid field.
    """
    if end_seconds is None:
        return None
    seconds = evidence_timestamp_seconds(timestamp)
    if seconds is None or seconds <= end_seconds + EVIDENCE_TIMESTAMP_TOLERANCE_SECONDS:
        return None
    end_label = format_timestamp_seconds(math.ceil(end_seconds), include_ms=False)
    return (
        f"{field_name} {timestamp} is after the end of the recording ({end_label}); "
        "cite the moment in the transcript where the evidence occurs."
    )


@dataclass
class SheetCheck:
    """A scorer's reply, validated: the sheet it would write, and what is wrong.

    ``issues`` is everything the repair prompt lists. ``fatal`` is the subset
    (in plain words) that forbids writing the sheet at all once the repairs
    are spent; anything else left over is written into the sheet's
    ``warnings`` beside the placeholder the validator used for it.
    """

    payload: dict
    issues: list[str]
    fatal: list[str] = field(default_factory=list)


def unusable_sheet_reasons(
    *,
    total: int,
    defaulted: list[str],
    has_real_evidence: bool,
) -> list[str]:
    """The rules both scorers share for "this sheet is not the model's marks".

    ``defaulted`` names the criteria the validator had to fill in itself (no
    answer, or an answer with no valid verdict). One or a few of those are
    written as No / None with a warning; when they are most of the sheet, or
    no criterion carries the model's own evidence, the marks would be the
    validator's rather than the model's.
    """
    reasons: list[str] = []
    if total <= 0:
        return ["The reply contains no criteria."]
    if len(defaulted) * 2 > total:
        reasons.append(f"{len(defaulted)} of {total} criteria have no usable answer.")
    if not has_real_evidence:
        reasons.append("No criterion carries the model's own evidence.")
    return reasons
