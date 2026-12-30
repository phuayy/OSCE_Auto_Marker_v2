"""Content marking: the prompt, the rubric extraction and the sheet validator.

Everything a content marker needs *except* the model call lives here, so that
every process which marks — the single-model assessor today, each marker of a
multi-model panel and the panel's adjudicator later — builds the same prompt
from the same inputs and validates the reply against the same rules. Two
markers that must be given "the same prompt and the same transcript" get that
by construction rather than by two scripts staying in step.

``PROMPT_VERSION`` is stamped on every sheet. Bump it whenever the wording of
either prompt changes: sheets produced under different prompt versions are not
comparable, and the agreement statistics a panel reports assume they are.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from rubric_section import affirmed_flags
from transcript_guard import TRANSCRIPT_GUARD, transcript_block
from llm_bootstrap import (
    SheetCheck,
    evidence_timestamp_range_issue,
    match_criteria_answers,
    normalize_timestamp,
    read_generic_text,
    read_json_transcript_text,
    unusable_sheet_reasons,
)

ROOT_DIR = Path(__file__).resolve().parents[1]

# Bump on any change to build_system_prompt / build_user_prompt wording.
PROMPT_VERSION = "content-marking-v4"
# Bump on any change to the adjudication or feedback-merge wording. Recorded on
# a panel's adjudication record, separately from the markers' prompt version.
ADJUDICATION_PROMPT_VERSION = "content-adjudication-v3"

MAX_CASE_STUDY_CONTEXT_CHARS = 36_000
MAX_RUBRIC_SECTION_CHARS = 48_000
MAX_TRANSCRIPT_CHARS = 60_000
# Empty/very short content (below this many characters) is treated as a truncated
# response and triggers a retry instead of falling through to "default everything
# to No / no evidence" in the validator.
MIN_VALID_CONTENT_CHARS = 40


def read_pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as error:
        raise RuntimeError(
            "Missing dependency 'pypdf'. Install it with `uv sync` to score from case-study PDFs."
        ) from error

    parts: list[str] = []
    try:
        with path.open("rb") as pdf_file:
            reader = PdfReader(pdf_file)
            for page_index, page in enumerate(reader.pages, start=1):
                page_text = (page.extract_text() or "").strip()
                if page_text:
                    parts.append(f"[Page {page_index}]\n{page_text}")
    except Exception as error:  # pragma: no cover - defensive branch
        raise RuntimeError(f"Failed to open PDF {path.name}: {error}") from error

    if not parts:
        raise RuntimeError(f"No extractable text found in PDF {path.name}.")

    return "\n\n".join(parts)


SRT_TIMESTAMP_PATTERN = re.compile(
    r"(?P<start>\d{2}:\d{2}:\d{2}[,\.]\d{3})\s*-->\s*(?P<end>\d{2}:\d{2}:\d{2}[,\.]\d{3})"
)


def read_srt_transcript_text(path: Path) -> str:
    raw_text = read_generic_text(path)
    lines = raw_text.splitlines()

    segments: list[str] = []
    current_start: str | None = None
    current_end: str | None = None
    text_lines: list[str] = []

    def flush_segment() -> None:
        if current_start and current_end and text_lines:
            joined_text = " ".join(text_lines).strip()
            if joined_text:
                segments.append(f"{current_start} - {current_end} | {joined_text}")

    for line in lines:
        stripped = line.strip()
        if not stripped:
            flush_segment()
            current_start = None
            current_end = None
            text_lines = []
            continue

        if stripped.upper() == "WEBVTT":
            continue

        timestamp_match = SRT_TIMESTAMP_PATTERN.search(stripped)
        if timestamp_match:
            current_start = timestamp_match.group("start").replace(",", ".")
            current_end = timestamp_match.group("end").replace(",", ".")
            continue

        if stripped.isdigit() and current_start is None and not text_lines:
            continue

        text_lines.append(stripped)

    flush_segment()

    if segments:
        return "\n".join(segments)

    return raw_text


def read_file_as_context_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return read_pdf_text(path)
    if suffix in {".srt", ".vtt"}:
        return read_srt_transcript_text(path)
    if suffix == ".json":
        return read_json_transcript_text(path)
    return read_generic_text(path)


def normalize_is_critical(value: Any) -> bool:
    if isinstance(value, bool):
        return value

    token = str(value or "").strip().lower()
    if token in {"true", "yes", "y", "critical", "1"}:
        return True
    if token in {"false", "no", "n", "non-critical", "0"}:
        return False

    return False


def clean_rubric_label(text: str) -> str:
    cleaned = str(text or "")
    cleaned = re.sub(r"\[\s*critical\s+criteria\s*\]", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\b(GATHERING INFORMATION\s*/\s*INTRODUCTION|MONITORING\s*/\s*FOLLOW-?UP)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\bOPTION\s*/\s*MANAGEMENT STRATEGIES(?:\s*\([^)]*\)?)?",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\bYES\s+NO\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -:;,.\t\n")
    return cleaned


# Read through ``affirmed_flags``: a negated tag ("[NON-CRITICAL CRITERIA]") is not this one.
_CRITICAL_CRITERIA_TAG_RE = re.compile(r"\[\s*critical\s+criteria\s*\]|\bcritical\s+criteria\b", flags=re.IGNORECASE)

# A criterion starts where the rubric's numbered list does: a number and a dot
# opening a line. "aged 65. " in the middle of a criterion's own prose is not a
# list marker, and neither is a number the PDF's line wrap happened to leave at
# the start of a line -- which is why the number must also be the next one in
# sequence (see below). ``(?!\d)`` keeps a decimal such as "2.5 mg" out.
_CRITERION_MARKER_RE = re.compile(r"^[ \t]*(\d{1,2})\.(?!\d)[ \t]*", flags=re.MULTILINE)
# The pass rule under the last criterion: "Cut Score: 4/8", or "TO PASS, STUDENT
# MUST SCORE >=5 ... & MEET ALL CRITICAL CRITERIA" -- whose "critical criteria"
# would otherwise also flag the last criterion as critical.
_CRITERION_END_RE = re.compile(
    r"cut\s+score\b|references?\s*:|\bto\s+pass\s*,?\s+(?:the\s+)?students?\s+must\b",
    flags=re.IGNORECASE,
)


def extract_rubric_criteria_from_case_study_rubric(rubric_section: str) -> list[dict[str, Any]]:
    """The rubric's numbered criteria, in order.

    Numbering counts only as list structure: a marker must open a line *and*
    be the next number after the previous criterion (starting at 1). Anything
    else -- a figure in a sentence, a wrapped "65." -- stays inside the
    criterion it belongs to instead of splitting it in two.
    """
    text = str(rubric_section or "")
    if not text.strip():
        return []

    markers: list[re.Match[str]] = []
    for match in _CRITERION_MARKER_RE.finditer(text):
        if int(match.group(1)) == len(markers) + 1:
            markers.append(match)

    criteria: list[dict[str, Any]] = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        body = text[marker.end() : end]
        terminator = _CRITERION_END_RE.search(body)
        if terminator:
            body = body[: terminator.start()]

        raw_label = " ".join(body.split())
        if not raw_label:
            continue

        is_critical = bool(affirmed_flags(raw_label, _CRITICAL_CRITERIA_TAG_RE))
        label = clean_rubric_label(raw_label)
        if not label:
            continue

        criteria.append({"label": label, "is_critical": is_critical})

    return criteria


# The two standards every content prompt shares. The markers are marked
# against them; the adjudicator is handed the same text verbatim, because a
# third voice applying a *stricter* standard is the documented way to drag a
# whole panel's marks down. Extracted as constants so the wording can only
# ever exist once.
TRANSCRIPT_RELIABILITY_CONTEXT = """CRITICAL reliability context (read carefully):
- The transcript and speaker diarization were produced by an automated speech-to-text
  model. There WILL be transcription errors, incorrect speaker tags, dropped words,
  misheard medical/drug names (e.g. "clotrimazole" turning into "clarithrolaceae"),
  garbled numbers, and ambiguous turn boundaries.
- Interpret garbled lines charitably. If a word sounds like a plausible misheard
  version of a clinically-relevant term that fits the context, treat it as if the
  student said the correct term. Do NOT penalise the student for transcription
  artefacts. Be CONSISTENT across criteria when judging the same evidence.
- The student is the speaker performing the clinician role — eliciting history,
  examining, explaining, and managing. The actor-patient answers and volunteers
  information. Speaker tags are unreliable: attribute behaviour by conversational
  role, not by tag. If a turn is mislabelled, score the behaviour, not the label.
- For a "No" verdict, there is no evidence moment to cite. Instead cite the moment
  where the behaviour was expected — e.g. the phase of the consultation it belongs
  to — or the closest related exchange. Never invent a timestamp outside the
  transcript's range."""

LENIENCY_POLICY = """Leniency policy (very important — markers are generally lenient):
- Real human OSCE markers grade leniently. When the evidence is borderline, lean
  toward "Yes".
- You only need PARTIAL or INDIRECT evidence to award "Yes" — e.g. an implied
  acknowledgment, an indirect question, a paraphrased equivalent, or a fragment of
  the expected behaviour is enough. Whole-sentence verbatim is NOT required.
- Mark "No" when, after a full read of the transcript, you find no evidence —
  direct or implied — that the student addressed the criterion. If the transcript
  contains no assessable student speech at all, mark every criterion "No" and say
  so in the reason.
- Leniency applies to interpreting real evidence charitably; it is not a licence
  to credit behaviour the encounter does not show. Absence of explicit phrasing is
  not the same as absence of behaviour when the conversation genuinely implies
  it — but no evidence at all is not a reasonable implication.
- For critical criteria, still apply leniency: indirect or partial evidence still
  counts as "Yes"."""


def criteria_for_prompt(rubric_criteria: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rubric as the model sees it: each criterion numbered by its 1-based
    position, the id every answer must echo so it is scored against the
    criterion it names rather than the slot it landed in."""
    return [
        {"id": index, "label": item.get("label"), "is_critical": bool(item.get("is_critical"))}
        for index, item in enumerate(rubric_criteria, start=1)
    ]


def build_system_prompt(rubric_criteria: list[dict[str, Any]]) -> str:
    rubric_criteria_text = json.dumps(criteria_for_prompt(rubric_criteria), ensure_ascii=False, indent=2)

    rubric_requirement = (
        "Use exactly the rubric criteria list below, preserve order, preserve critical flags, and output exactly one item per criterion, "
        "copying that criterion's id and label exactly."
        if rubric_criteria
        else "Infer criteria and critical criteria from the rubric section at the end of the CASE STUDY content only."
    )

    return f"""
You are an OSCE assessment model evaluating a doctor/student interaction with an actor-patient.

{TRANSCRIPT_GUARD}

{TRANSCRIPT_RELIABILITY_CONTEXT}

{LENIENCY_POLICY}

Marking procedure:
1. Identify the student (see reliability context above).
2. Read the entire transcript before scoring anything.
3. For each criterion, locate the best evidence moment before deciding.
4. Decide Yes/No under the leniency policy above.
5. Cite that moment.

Scoring behavior:
- Score strictly against the rubric section extracted from the end of the case-study PDF.
- Use CASE STUDY CONTEXT for clinical interpretation, but use RUBRIC SECTION for scoring criteria and critical flags.
- In the rubric section, only score criteria that are explicitly Yes/No markable.
- Ignore non-scorable fields (notes, comments, totals, metadata, signatures, free-text admin fields).
- Use only values \"Yes\" or \"No\" for each criterion.
- Each criterion MUST include a timestamp from the transcript (format HH:MM:SS, drop
  milliseconds) pointing to the evidence moment — or, for a \"No\", the moment the
  behaviour was expected (see reliability context above).
- If evidence is ambiguous due to transcript quality, lean \"Yes\" and cite the closest moment.
- In \"reason\", state the observable behaviour and where it occurred — paraphrase, do
  not quote the transcript. For \"No\", state what was expected and absent.
- Critical criteria fail the whole assessment when marked \"No\". Apply the same
  leniency as any other criterion, but make the evidence basis in \"reason\" explicit.
- {rubric_requirement}

You must return ONLY valid JSON, with no markdown and no additional text.

Required JSON shape:
{{
  "session_id": "string",
  "transcript_file": "string",
  "case_study_file": "string",
    "rubric_file": "embedded_in_case_study_pdf",
  "criteria": [
    {{
      "id": 1,
      "label": "full criterion label, exactly as listed",
            "is_critical": true,
      "value": "Yes",
            "timestamp": "HH:MM:SS",
      "reason": "one or more evidence-based sentences"
    }}
  ],
  "keep_start_stop": {{
        "keep": "1-3 coaching sentences for what the student should continue doing",
        "start": "1-3 coaching sentences for what the student should start doing",
        "stop": "1-3 coaching sentences for what the student should stop doing"
  }},
    "overall_summary": "2-4 concise sentences"
}}

KEEP/START/STOP requirements:
- Feedback must be directed to the STUDENT'S performance.
- Feedback must reflect rubric criteria performance.
- Do NOT quote transcript lines.
- Do NOT include speaker tags (e.g., SPEAKER_01) or timestamps.

Rubric criteria to use when available:
{rubric_criteria_text}
""".strip()


def build_user_prompt(
    session_id: str,
    transcript_path: Path,
    case_study_path: Path,
    rubric_criteria: list[dict[str, Any]],
    transcript_text: str,
    case_study_context_text: str,
    rubric_section_text: str,
) -> str:
    rubric_criteria_block = (
        json.dumps(criteria_for_prompt(rubric_criteria), ensure_ascii=False, indent=2)
        if rubric_criteria
        else "[No structured extraction available: infer from rubric section only.]"
    )

    return f"""
Please assess this OSCE consultation and return the required JSON only.

Session metadata:
- session_id: {session_id}
- transcript_file: {transcript_path}
- case_study_file: {case_study_path}
- rubric_file: embedded_in_case_study_pdf

Scoring source of truth:
- Use only the RUBRIC SECTION (copied below from the end of the case-study PDF) for criteria and critical criteria.
- Do not use any external rubric file.
- Include only criteria that are marked Yes/No in that rubric section.
- Preserve the parsed criteria list order and critical flags exactly when provided.
- Give every criterion item the "id" and "label" of the parsed criterion it answers, exactly as listed.
- Provide a "timestamp" for every criterion using the transcript timestamps (format HH:MM:SS).

Parsed rubric criteria (if available):
---
{rubric_criteria_block}
---

Case study context (non-rubric):
---
{case_study_context_text}
---

Rubric section from end of case study PDF:
---
{rubric_section_text}
---

Transcript content (timestamps included):
{transcript_block(transcript_text)}
""".strip()


def normalize_yes_no(value: Any) -> str | None:
    token = str(value or "").strip().lower()
    if token == "yes":
        return "Yes"
    if token == "no":
        return "No"
    return None


def looks_like_transcript_quote(text: str) -> bool:
    value = str(text or "").strip()
    if not value:
        return False

    patterns = [
        r"\[\s*speaker_[^\]]+\]",
        r"\bspeaker[_\s]?\d+\b",
        r"\[[^\]]+\]:",
        r"\b\d{1,2}:\d{2}\b",
        r"\b--?>\b",
    ]

    if any(re.search(pattern, value, flags=re.IGNORECASE) for pattern in patterns):
        return True

    if len(value.split()) > 70:
        return True

    return False


def compute_scoring_summary(criteria: list[dict[str, Any]]) -> dict[str, Any]:
    total_criteria = len(criteria)
    yes_count = sum(1 for item in criteria if item.get("value") == "Yes")
    no_count = total_criteria - yes_count

    critical_criteria = [item for item in criteria if item.get("is_critical") is True]
    critical_total = len(critical_criteria)
    critical_yes = sum(1 for item in critical_criteria if item.get("value") == "Yes")
    critical_no = critical_total - critical_yes

    has_critical_failure = critical_no > 0
    has_majority_failure = (yes_count * 2) < total_criteria if total_criteria > 0 else True

    if total_criteria == 0:
        pass_fail = "Fail"
        decision_reason = "Fail: no scorable criteria were produced from the rubric."
    elif has_critical_failure:
        pass_fail = "Fail"
        decision_reason = "Fail: at least one critical criterion is marked No."
    elif has_majority_failure:
        pass_fail = "Fail"
        decision_reason = "Fail: fewer than half of all criteria are marked Yes."
    else:
        pass_fail = "Pass"
        decision_reason = "Pass: all critical criteria are Yes and at least half of all criteria are Yes."

    return {
        "total_criteria": total_criteria,
        "yes_count": yes_count,
        "no_count": no_count,
        "critical_total": critical_total,
        "critical_yes": critical_yes,
        "critical_no": critical_no,
        "pass_fail": pass_fail,
        "decision_reason": decision_reason,
    }


# The reason the validator writes for a criterion it had to fill in itself.
PLACEHOLDER_REASON = "No explicit evidence provided."


def validate_output(
    payload: dict[str, Any],
    rubric_criteria: list[dict[str, Any]],
    *,
    transcript_end: float | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """The sheet and every issue the repair prompt lists; see ``check_output``."""
    check = check_output(payload, rubric_criteria, transcript_end=transcript_end)
    return check.payload, check.issues


def check_output(
    payload: dict[str, Any],
    rubric_criteria: list[dict[str, Any]],
    *,
    transcript_end: float | None = None,
) -> SheetCheck:
    """Validate a content reply against the rubric.

    Every problem is an issue for the repair loop. Only some of them stop the
    sheet being written once the repairs are spent (``SheetCheck.fatal``): no
    criteria at all, most criteria left to the validator, no evidence of the
    model's own, a **critical** criterion with no usable verdict — the
    validator's placeholder "No" there would fail the student on its own — or
    placeholders that together decide the pass/fail. A
    non-critical criterion still unanswered is written as "No" and the issue
    goes to ``warnings``, as do feedback-style complaints, a missing reason,
    and an evidence timestamp the recording never reached (``transcript_end``,
    the transcript's last moment; the timestamp is replaced by the 00:00:00
    placeholder).

    A "No" the validator filled in carries ``"placeholder": True``; a model's
    own answer never has the key. A panel reads it: that marker has no vote.
    """
    issues: list[str] = []
    fatal: list[str] = []
    defaulted: list[str] = []

    criteria = payload.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        issues.append("Field 'criteria' must be a non-empty array.")
        criteria = []

    def checked_timestamp(index: int, source: dict[str, Any]) -> str:
        normalized = normalize_timestamp(source.get("timestamp") or source.get("evidence_timestamp"))
        if normalized is None:
            issues.append(f"criteria[{index}] missing or invalid timestamp (expected HH:MM:SS).")
            return "00:00:00"
        range_issue = evidence_timestamp_range_issue(f"criteria[{index}] timestamp", normalized, transcript_end)
        if range_issue:
            issues.append(range_issue)
            return "00:00:00"
        return normalized

    normalized_criteria: list[dict[str, Any]] = []
    if rubric_criteria:
        expected_count = len(rubric_criteria)
        if len(criteria) != expected_count:
            issues.append(
                "Criteria count must match extracted rubric criteria exactly. "
                f"Expected {expected_count}, got {len(criteria)}."
            )

        expected = [
            (index, str(item.get("label", f"Criterion {index}")).strip() or f"Criterion {index}")
            for index, item in enumerate(rubric_criteria, start=1)
        ]
        matched, match_issues = match_criteria_answers(criteria, expected)
        issues.extend(match_issues)

        for (index, label), expected_item, source_item in zip(expected, rubric_criteria, matched, strict=True):
            is_critical = bool(expected_item.get("is_critical"))
            normalized_value = None if source_item is None else normalize_yes_no(source_item.get("value"))
            if source_item is not None and normalized_value is None:
                issues.append(f"criteria[{index}] value must be exactly Yes or No.")
            if normalized_value is None:
                # Unanswered, ambiguous or no verdict: the issue says so and
                # drives the repair; the placeholder credits nothing.
                defaulted.append(label)
                if is_critical:
                    fatal.append(f"Critical criterion {index} ({label!r}) has no usable answer.")
            if source_item is None:
                normalized_criteria.append(
                    {
                        "id": index,
                        "label": label,
                        "is_critical": is_critical,
                        "value": "No",
                        "timestamp": "00:00:00",
                        "reason": PLACEHOLDER_REASON,
                        "placeholder": True,
                    }
                )
                continue

            reason = str(source_item.get("reason", "")).strip()
            if not reason:
                issues.append(f"criteria[{index}] missing reason.")
                reason = PLACEHOLDER_REASON

            normalized_criteria.append(
                {
                    "id": index,
                    "label": label,
                    "is_critical": is_critical,
                    "value": normalized_value or "No",
                    "timestamp": checked_timestamp(index, source_item),
                    "reason": reason,
                    **({"placeholder": True} if normalized_value is None else {}),
                }
            )
    else:
        for index, item in enumerate(criteria, start=1):
            if not isinstance(item, dict):
                issues.append(f"criteria[{index}] must be an object.")
                continue

            label = str(item.get("label", "")).strip()
            if not label:
                issues.append(f"criteria[{index}] missing non-empty label.")
                label = f"Criterion {index}"

            normalized_value = normalize_yes_no(item.get("value"))
            if normalized_value is None:
                issues.append(f"criteria[{index}] value must be exactly Yes or No.")
                defaulted.append(label)

            normalized_is_critical = normalize_is_critical(item.get("is_critical"))
            if normalized_is_critical and normalized_value is None:
                fatal.append(f"Critical criterion {index} ({label!r}) has no usable answer.")

            reason = str(item.get("reason", "")).strip()
            if not reason:
                issues.append(f"criteria[{index}] missing reason.")
                reason = PLACEHOLDER_REASON

            normalized_criteria.append(
                {
                    "label": label,
                    "is_critical": normalized_is_critical,
                    "value": normalized_value or "No",
                    "timestamp": checked_timestamp(index, item),
                    "reason": reason,
                    **({"placeholder": True} if normalized_value is None else {}),
                }
            )

    keep_start_stop = payload.get("keep_start_stop")
    if not isinstance(keep_start_stop, dict):
        issues.append("Field 'keep_start_stop' must be an object.")
        keep_start_stop = {}

    normalized_kss: dict[str, str] = {}
    for key in ("keep", "start", "stop"):
        text = str(keep_start_stop.get(key, "")).strip()
        if not text:
            issues.append(f"keep_start_stop.{key} must contain at least one sentence.")
            text = "Insufficient detail provided to generate this feedback item."
        elif looks_like_transcript_quote(text):
            issues.append(
                f"keep_start_stop.{key} must be coaching feedback for the student, not transcript quotes or speaker-tag snippets."
            )
        normalized_kss[key] = text

    normalized_payload = {
        "session_id": str(payload.get("session_id", "")).strip(),
        "transcript_file": str(payload.get("transcript_file", "")).strip(),
        "case_study_file": str(payload.get("case_study_file", "")).strip(),
        "rubric_file": str(payload.get("rubric_file", "")).strip() or "embedded_in_case_study_pdf",
        "criteria": normalized_criteria,
        "keep_start_stop": normalized_kss,
        "overall_summary": str(payload.get("overall_summary", "")).strip(),
    }

    if not normalized_payload["overall_summary"]:
        issues.append("Field 'overall_summary' must be a non-empty string.")
        normalized_payload["overall_summary"] = "Summary unavailable."

    has_real_evidence = any(item["reason"] != PLACEHOLDER_REASON for item in normalized_criteria)
    fatal = [
        *unusable_sheet_reasons(
            total=len(normalized_criteria), defaulted=defaulted, has_real_evidence=has_real_evidence
        ),
        *fatal,
    ]
    if not fatal and placeholders_decide_verdict(normalized_criteria):
        fatal.append(f"The {len(defaulted)} criteria with no usable answer decide the pass/fail verdict.")
    return SheetCheck(normalized_payload, issues, fatal)


def placeholders_decide_verdict(criteria: list[dict[str, Any]]) -> bool:
    """True when the validator's placeholder "No"s are what make the sheet fail.

    The placeholder is written as a mark the examiner cannot tell from the
    model's, so it may stand only where it changes nothing that matters: the
    same sheet with every placeholder answered Yes must reach the same verdict.
    """
    favourable = [{**item, "value": "Yes"} if item.get("placeholder") else item for item in criteria]
    return compute_scoring_summary(criteria)["pass_fail"] != compute_scoring_summary(favourable)["pass_fail"]


# Extracted so the wording can only ever exist once (matches
# TRANSCRIPT_RELIABILITY_CONTEXT / LENIENCY_POLICY above). The "fix only the
# listed issues" line stops a repair pass from silently revising a verdict
# that had no issue in the first place.
CONTENT_REPAIR_PREAMBLE = """Your previous response failed validation. Return corrected JSON only, with no markdown.
Fix only the listed issues below and keep your reasoning evidence-based. Do not
change verdicts, timestamps, or reasons for criteria that had no issue:"""


def build_follow_up_messages(
    base_messages: list[dict[str, Any]],
    first_message: Any,
    issues: list[str],
) -> list[dict[str, Any]]:
    assistant_message: dict[str, Any] = {
        "role": "assistant",
        "content": first_message.content or "",
    }

    reasoning_details = getattr(first_message, "reasoning_details", None)
    if reasoning_details is not None:
        assistant_message["reasoning_details"] = reasoning_details

    issue_lines = "\n".join(f"- {issue}" for issue in issues)
    repair_instruction = f"{CONTENT_REPAIR_PREAMBLE}\n{issue_lines}"

    return [*base_messages, assistant_message, {"role": "user", "content": repair_instruction}]


# --- panel adjudication ---------------------------------------------------
#
# The adjudicator never re-marks a sheet. It is shown only the criteria the
# markers split on, each with every marker's position and the transcript
# around the moments they cited, and it answers those and nothing else. The
# marker positions are labelled by letter in an order the caller shuffled, so
# "first" carries no information a model could lean on.

ADJUDICATION_MIN_VALID_CONTENT_CHARS = 20

# Values the adjudicator may use for "sided_with", besides a marker letter.
SIDED_WITH_NEITHER = "neither"


def marker_letter(position: int) -> str:
    """``0 -> "A"``, ``1 -> "B"``… — how the adjudicator refers to a marker."""
    return chr(ord("A") + position)


def build_adjudication_system_prompt() -> str:
    return f"""
You are the adjudicating examiner on an OSCE marking panel. Several examiners marked the
same student consultation independently against the same rubric. They agreed on most
criteria; those are already settled. You decide ONLY the criteria listed in the request,
where the examiners disagreed.

{TRANSCRIPT_GUARD}

{TRANSCRIPT_RELIABILITY_CONTEXT}

{LENIENCY_POLICY}

How to decide:
- Apply exactly the leniency policy above. You are not a stricter marker than the panel.
- Decide from the transcript excerpts, not from how confidently an examiner wrote.
  An examiner's reason is a pointer to evidence, not evidence itself.
- The examiners are labelled by letter in a random order that carries no meaning.
  Do not favour the first position, the longer reason, or any letter.
- Every excerpt is the transcript around the moment that examiner cited. If neither
  excerpt supports a criterion, the leniency policy still applies: withhold "Yes"
  only when the evidence clearly shows the student did not address it.
- Use only the values "Yes" or "No".
- Give a timestamp (HH:MM:SS) from the excerpts pointing at the decisive moment.

You must return ONLY valid JSON, with no markdown and no additional text.

Required JSON shape:
{{
  "resolutions": [
    {{
      "index": 1,
      "value": "Yes",
      "timestamp": "HH:MM:SS",
      "reason": "one or two evidence-based sentences",
      "sided_with": "A",
      "confidence": 0.8
    }}
  ]
}}

Rules for the fields:
- "index" is the criterion number exactly as given in the request; return one item per
  disputed criterion and no others.
- "sided_with" is the letter of the examiner whose verdict you agree with. If several
  examiners share your verdict, side with the one whose reasoning best matches yours.
  Use "{SIDED_WITH_NEITHER}" only when your reasoning differs from all of them.
- "confidence" is a number from 0 to 1: 1.0 = decisive evidence either way; ~0.7 = clear
  but incomplete evidence; ~0.5 = genuinely torn, resolved by the leniency policy; below
  0.4 = essentially a coin-flip resolved by leniency.
""".strip()


def build_adjudication_user_prompt(session_id: str, disputes: list[dict[str, Any]]) -> str:
    """``disputes`` items: ``{"index", "label", "is_critical", "positions": [
    {"letter", "value", "timestamp", "reason", "evidence"}, ...]}`` with the
    positions already in the shuffled order they should be shown in."""
    blocks: list[str] = []
    for dispute in disputes:
        lines = [
            f"Criterion {int(dispute['index'])}: {dispute['label']}",
            f"Critical criterion: {'yes' if dispute.get('is_critical') else 'no'}",
        ]
        for position in dispute.get("positions") or []:
            evidence = str(position.get("evidence") or "").strip()
            lines.extend(
                [
                    "",
                    f"Examiner {position['letter']} marked: {position['value']} "
                    f"(cited {position.get('timestamp') or 'no timestamp'})",
                    f"Examiner {position['letter']} reason:",
                    transcript_block(position.get("reason") or "(none given)"),
                    f"Transcript around the moment Examiner {position['letter']} cited:",
                    transcript_block(
                        evidence or "(no transcript within the window — the cited moment may be wrong)"
                    ),
                ]
            )
        blocks.append("\n".join(lines))
    body = "\n\n==========\n\n".join(blocks)
    return f"""
Session {session_id}. Decide the disputed criteria below and return the required JSON only.

{body}
""".strip()


def build_adjudication_messages(session_id: str, disputes: list[dict[str, Any]]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": build_adjudication_system_prompt()},
        {"role": "user", "content": build_adjudication_user_prompt(session_id, disputes)},
    ]


def validate_adjudication_output(
    payload: dict[str, Any],
    disputes: list[dict[str, Any]],
    *,
    transcript_end: float | None = None,
) -> tuple[dict[int, dict[str, Any]], list[str]]:
    """Check the adjudicator's reply against the disputes it was asked about.

    Returns the usable resolutions keyed by criterion index (1-based, as
    prompted) and the list of problems. A resolution that is missing or
    malformed is simply absent from the map; the caller decides whether to
    re-prompt or fall back to the tie-break for that criterion.
    """
    issues: list[str] = []
    expected = {int(item["index"]): item for item in disputes}

    raw = payload.get("resolutions")
    if not isinstance(raw, list) or not raw:
        return {}, ["Field 'resolutions' must be a non-empty array."]

    resolutions: dict[int, dict[str, Any]] = {}
    answered_twice: set[int] = set()
    for item in raw:
        if not isinstance(item, dict):
            issues.append("Every resolution must be an object.")
            continue
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            issues.append(f"A resolution has a non-integer index ({item.get('index')!r}).")
            continue
        if index not in expected:
            issues.append(f"Resolution index {index} was not a disputed criterion.")
            continue
        if index in resolutions or index in answered_twice:
            if index not in answered_twice:
                issues.append(f"Disputed criterion {index} was resolved more than once; resolve it exactly once.")
            answered_twice.add(index)
            resolutions.pop(index, None)
            continue
        value = normalize_yes_no(item.get("value"))
        if value is None:
            issues.append(f"resolutions[{index}] value must be exactly Yes or No.")
            continue
        reason = str(item.get("reason") or "").strip()
        if not reason:
            issues.append(f"resolutions[{index}] missing reason.")
            continue
        timestamp = normalize_timestamp(item.get("timestamp"))
        if timestamp is None:
            issues.append(f"resolutions[{index}] missing or invalid timestamp (expected HH:MM:SS).")
            timestamp = "00:00:00"
        else:
            range_issue = evidence_timestamp_range_issue(
                f"resolutions[{index}] timestamp", timestamp, transcript_end
            )
            if range_issue:
                issues.append(range_issue)
                timestamp = "00:00:00"
        verdicts = {
            str(position["letter"]).upper(): position.get("value")
            for position in (expected[index].get("positions") or [])
        }
        # Provenance only: a letter that did not give this verdict names nobody,
        # and is not worth a paid repair.
        sided_raw = str(item.get("sided_with") or "").strip().upper()
        sided_with = sided_raw if verdicts.get(sided_raw) == value else None
        confidence: float | None
        try:
            confidence = float(item.get("confidence")) if item.get("confidence") is not None else None
        except (TypeError, ValueError):
            confidence = None
        if confidence is not None:
            confidence = min(1.0, max(0.0, confidence))
        resolutions[index] = {
            "index": index,
            "value": value,
            "timestamp": timestamp,
            "reason": reason,
            "sided_with": sided_with,
            "confidence": confidence,
        }

    for index in expected:
        if index not in resolutions:
            issues.append(f"No usable resolution for disputed criterion {index}.")
    return resolutions, issues


def enforce_expected_resolutions_array(raw_content: str, expected_len: int | None) -> None:
    """Router-level check: a reply whose resolutions array is the wrong length
    is retried as a transport-class failure, like a short criteria array."""
    if not expected_len or expected_len <= 0:
        return
    try:
        data = json.loads(raw_content)
    except (TypeError, ValueError):
        return
    if not isinstance(data, dict):
        return
    resolutions = data.get("resolutions")
    if not isinstance(resolutions, list):
        raise RuntimeError("Model JSON had missing or non-array field 'resolutions'. This is retryable.")
    if len(resolutions) != expected_len:
        raise RuntimeError(
            "Model JSON had an incomplete resolutions array "
            f"(expected {expected_len}, got {len(resolutions)}). This is retryable."
        )


# --- panel feedback merge ---------------------------------------------------
#
# Coaching feedback is free text, and here — unlike the marks — merging is the
# right operation: the student should get one set of Keep/Start/Stop notes
# that reflects the final verdicts, not two sets that may contradict them.


def build_feedback_merge_system_prompt() -> str:
    return f"""
You are the adjudicating examiner on an OSCE marking panel, writing the student's final
coaching feedback. Several examiners each wrote Keep/Start/Stop notes and a summary. The
panel has since settled every rubric criterion; the final verdicts are given.

{TRANSCRIPT_GUARD}

Write ONE merged set of notes that:
- reflects the FINAL verdicts (a criterion the panel awarded is not something to "start"),
  including any critical criterion the panel marked "No",
- keeps the examiners' points where they agree and reconciles them where they differ,
- includes a point raised by only one examiner when it is consistent with the final
  verdicts — do not drop a valid point just because only one examiner made it,
- is directed to the STUDENT'S performance and reflects rubric criteria performance,
- does NOT quote transcript lines, speaker tags (e.g. SPEAKER_01) or timestamps,
- is written in a single examiner voice — never mention examiners, markers, votes, or
  the panel; the student reads this as one set of feedback, not a summary of a meeting.

You must return ONLY valid JSON, with no markdown and no additional text.

Required JSON shape:
{{
  "keep_start_stop": {{
    "keep": "1-3 coaching sentences for what the student should continue doing",
    "start": "1-3 coaching sentences for what the student should start doing",
    "stop": "1-3 coaching sentences for what the student should stop doing"
  }},
  "overall_summary": "2-4 concise sentences"
}}
""".strip()


def build_feedback_merge_user_prompt(
    session_id: str,
    final_criteria: list[dict[str, Any]],
    feedback_blocks: list[dict[str, Any]],
) -> str:
    """``feedback_blocks`` items: ``{"letter", "keep_start_stop", "overall_summary"}``."""
    verdict_lines = "\n".join(
        f"{index}. [{'critical' if item.get('is_critical') else 'non-critical'}] "
        f"{item.get('label')}: {item.get('value')}"
        for index, item in enumerate(final_criteria, start=1)
    )
    blocks: list[str] = []
    for block in feedback_blocks:
        notes = block.get("keep_start_stop") or {}
        blocks.append(
            "\n".join(
                [
                    f"Examiner {block['letter']}:",
                    f"- keep: {notes.get('keep') or '(none)'}",
                    f"- start: {notes.get('start') or '(none)'}",
                    f"- stop: {notes.get('stop') or '(none)'}",
                    f"- summary: {block.get('overall_summary') or '(none)'}",
                ]
            )
        )
    body = "\n\n".join(blocks)
    return f"""
Session {session_id}. Merge the examiners' feedback below into one, consistent with the final verdicts, and return the required JSON only.

Final verdicts:
{verdict_lines}

Examiners' feedback:
{transcript_block(body)}
""".strip()


def build_feedback_merge_messages(
    session_id: str,
    final_criteria: list[dict[str, Any]],
    feedback_blocks: list[dict[str, Any]],
) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": build_feedback_merge_system_prompt()},
        {"role": "user", "content": build_feedback_merge_user_prompt(session_id, final_criteria, feedback_blocks)},
    ]


def validate_feedback_output(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """The merged feedback in the sheet's own shape, with the same checks the
    marker's Keep/Start/Stop gets."""
    issues: list[str] = []
    notes_raw = payload.get("keep_start_stop")
    if not isinstance(notes_raw, dict):
        issues.append("Field 'keep_start_stop' must be an object.")
        notes_raw = {}
    notes: dict[str, str] = {}
    for key in ("keep", "start", "stop"):
        text = str(notes_raw.get(key, "")).strip()
        if not text:
            issues.append(f"keep_start_stop.{key} must contain at least one sentence.")
        elif looks_like_transcript_quote(text):
            issues.append(
                f"keep_start_stop.{key} must be coaching feedback for the student, not transcript quotes or speaker-tag snippets."
            )
        notes[key] = text
    summary = str(payload.get("overall_summary", "")).strip()
    if not summary:
        issues.append("Field 'overall_summary' must be a non-empty string.")
    return {"keep_start_stop": notes, "overall_summary": summary}, issues


def to_repo_relative(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT_DIR))
    except ValueError:
        return str(path.resolve())


__all__ = [
    "ADJUDICATION_MIN_VALID_CONTENT_CHARS",
    "ADJUDICATION_PROMPT_VERSION",
    "CONTENT_REPAIR_PREAMBLE",
    "LENIENCY_POLICY",
    "MAX_CASE_STUDY_CONTEXT_CHARS",
    "MAX_RUBRIC_SECTION_CHARS",
    "MAX_TRANSCRIPT_CHARS",
    "MIN_VALID_CONTENT_CHARS",
    "PROMPT_VERSION",
    "ROOT_DIR",
    "build_follow_up_messages",
    "build_system_prompt",
    "build_user_prompt",
    "clean_rubric_label",
    "compute_scoring_summary",
    "extract_rubric_criteria_from_case_study_rubric",
    "looks_like_transcript_quote",
    "normalize_is_critical",
    "normalize_yes_no",
    "read_file_as_context_text",
    "read_pdf_text",
    "read_srt_transcript_text",
    "SIDED_WITH_NEITHER",
    "TRANSCRIPT_RELIABILITY_CONTEXT",
    "build_adjudication_messages",
    "build_adjudication_system_prompt",
    "build_adjudication_user_prompt",
    "build_feedback_merge_messages",
    "build_feedback_merge_system_prompt",
    "build_feedback_merge_user_prompt",
    "enforce_expected_resolutions_array",
    "marker_letter",
    "to_repo_relative",
    "validate_adjudication_output",
    "validate_feedback_output",
]
