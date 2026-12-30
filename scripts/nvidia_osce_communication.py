#!/usr/bin/env python3
"""Communication rubric scorer (NVIDIA).

This scorer takes the parsed communication rubric JSON (produced by
scripts/parse_communication_rubric.py) and asks the model to assign each
criterion one of {"None", "Some", "Most", "All"} based on transcript evidence.

The model never sees raw point values. The points each label is worth come
from the rubric's ``scoring_scale`` (default All = 3, Most = 2, Some = 1,
None = 0 marks) and are applied server-side after the model returns its qualitative label, so the
scoring stays loyal to the rubric's intent and so future criteria (e.g. #2
using openSMILE prosody features) can be plugged into the same pipeline.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from env_loader import load_env_file
from llm_bootstrap import (
    ReasoningPolicy,
    RequestMode,
    SheetCheck,
    build_router_from_env,
    clip_text,
    describe_routing,
    evidence_timestamp_range_issue,
    match_criteria_answers,
    normalize_timestamp,
    read_bool_env,
    read_generic_text,
    read_int_env,
    request_timeout_from_env,
    safe_extract_payload,
    transcript_end_seconds,
    unusable_sheet_reasons,
    write_text_atomic,
)
from llm_bootstrap import (
    create_completion as complete_scoring,
)
from llm_bootstrap import (
    enforce_expected_criteria_array as enforce_expected_communication_criteria_or_raise_retry,
)
from llm_bootstrap import (
    read_json_transcript_text as read_transcript_text,
)
from scorer_env_allowlist import NVIDIA_OSCE_COMMUNICATION_ENV_ALLOWLIST
from scorer_inputs import optional_file, required_file, run_main, session_id_from
from transcript_guard import TRANSCRIPT_GUARD, transcript_block

ROOT_DIR = Path(__file__).resolve().parents[1]
read_json_transcript_text = partial(read_transcript_text, include_ms=False)
load_env_file(ROOT_DIR, allowed_keys=NVIDIA_OSCE_COMMUNICATION_ENV_ALLOWLIST)
STORAGE_DIR = ROOT_DIR / "storage"
COMM_SCORES_DIR = STORAGE_DIR / "output" / "communication_scores"
AUTH_DIR = STORAGE_DIR / "auth"
PARSED_RUBRIC_PATH = AUTH_DIR / "communication_rubric.json"

# Provider and model come from the settings-driven router (OSCE_LLM_ROUTING),
# exactly as they do for the content scorer. See scripts/llm_bootstrap.py.

MAX_TRANSCRIPT_CHARS = 60_000
MAX_AUDIO_CONTEXT_CHARS = 24_000
# Cap for the formatted OpenSMILE feature dump that gets injected separately
# into the user prompt. Most eGeMAPSv02 dumps are well under 20 kB.
MAX_OPEN_SMILE_CONTEXT_CHARS = 24_000
# See nvidia_osce_assessor.py — same defensive minimum, same reasoning limits.
MIN_VALID_CONTENT_CHARS = 40

from app.domain.communication_rubric import (  # noqa: E402
    DEFAULT_SCORING_SCALE,
    SCORE_LABELS,
    RubricValidationError,
    default_pass_threshold,
    normalize_scoring_scale,
    points_for_label,
)

# Default scale only; a rubric's own ``scoring_scale`` wins (rubric_scoring_scale).
SCORE_LABEL_TO_POINTS = dict(DEFAULT_SCORING_SCALE)
ALLOWED_SCORE_LABELS = list(SCORE_LABELS)


def rubric_scoring_scale(rubric: dict[str, Any]) -> dict[str, int]:
    """The rubric's points per label; an invalid one falls back to the default."""
    try:
        return normalize_scoring_scale(rubric.get("scoring_scale"))
    except RubricValidationError as exc:
        print(
            f"WARNING: rubric scoring_scale is invalid ({exc}); using the default scale.",
            file=sys.stderr,
        )
        return dict(DEFAULT_SCORING_SCALE)

# Bump on any change to build_system_prompt / build_user_prompt / build_repair_prompt
# wording. Stamped on every sheet, same contract as content_marking.PROMPT_VERSION:
# sheets from different prompt versions are not comparable.
COMMUNICATION_PROMPT_VERSION = "communication-scoring-v2"


# Temperature, top_p and max_tokens come from the shared environment defaults
# (see app.llm.runtime.request_defaults_from_env). Only the settings this
# scorer deliberately diverges on are read here.
#
# Reasoning is ON by default and independent of the clinical scorer's switch:
# communication marking rewards judgement about tone and empathy, where the
# extra deliberation measurably improves the evidence quotes.
COMMUNICATION_ENABLE_THINKING = read_bool_env("NVIDIA_COMMUNICATION_ENABLE_THINKING", True)
COMMUNICATION_REASONING_BUDGET = read_int_env(
    "LLM_REASONING_BUDGET", read_int_env("NVIDIA_REASONING_BUDGET", 16384)
)
# Longer than the clinical scorer's 360 when nothing is set: reasoning plus an
# OpenSMILE feature dump regularly pushes a single call past ten minutes, and
# some valid replies past fifteen. 1800 s is the whole default token budget
# (24,576) at 14 tokens a second; longer only delays the fallback when a
# connection hangs.
REQUEST_TIMEOUT_SECONDS = request_timeout_from_env(1800.0)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Generate communications rubric scoring JSON. Uses the parsed rubric JSON at "
            f"{PARSED_RUBRIC_PATH} (override with --parsed-rubric)."
        )
    )
    parser.add_argument("--session-id", help="Session ID (defaults to the transcript file's stem)")
    parser.add_argument(
        "--transcript",
        required=True,
        help="Normalised transcript JSON (storage/output/transcripts/<session-id>.json). Required.",
    )
    parser.add_argument(
        "--audio-professionalism",
        help="Audio professionalism JSON for this session. Optional; scored without it when omitted.",
    )
    parser.add_argument(
        "--parsed-rubric",
        help=(
            "Parsed communication rubric JSON path override. Defaults to "
            "storage/auth/communication_rubric.json."
        ),
    )
    parser.add_argument(
        "--rubric",
        help=(
            "[deprecated] Source rubric PDF path. Ignored when a parsed JSON is available. "
            "Kept for backward compatibility with older callers."
        ),
    )
    parser.add_argument(
        "--output",
        help="Output JSON path (defaults to storage/output/communication_scores/<session-id>.json)",
    )
    parser.add_argument(
        "--stdout-only",
        action="store_true",
        help="Print JSON to stdout and skip writing --output.",
    )
    return parser.parse_args()


def resolve_parsed_rubric_path(parsed_override: str | None) -> Path:
    if parsed_override:
        parsed_path = Path(parsed_override).expanduser().resolve()
        if not parsed_path.exists():
            raise FileNotFoundError(f"Parsed rubric override does not exist: {parsed_path}")
        return parsed_path

    if PARSED_RUBRIC_PATH.exists():
        return PARSED_RUBRIC_PATH

    raise FileNotFoundError(
        "No parsed communication rubric JSON found at "
        f"{PARSED_RUBRIC_PATH}. Run scripts/parse_communication_rubric.py first (the server "
        "does this automatically when the rubric PDF is uploaded)."
    )


def read_parsed_rubric(parsed_rubric_path: Path) -> dict[str, Any]:
    payload = json.loads(parsed_rubric_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Parsed rubric JSON is not an object.")

    criteria = payload.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        raise ValueError("Parsed rubric JSON does not contain any criteria.")

    return payload


def build_opensmile_block(audio_prof_payload: dict[str, Any] | None) -> str:
    """Return a deterministic, model-friendly dump of every available openSMILE
    eGeMAPSv02 functional feature for this session.

    The audio professionalism extractor now persists `full_feature_summary` (the
    complete openSMILE row keyed by feature name). For older payloads that only
    stored the abridged set (pitch_mean_semitone, loudness_mean, ...) we fall
    back to a summary view so the prompt is never silently empty.
    """
    if not isinstance(audio_prof_payload, dict):
        return "[opensmile_features_unavailable]"

    audio_features = audio_prof_payload.get("audio_features")
    if not isinstance(audio_features, dict):
        return "[opensmile_features_unavailable]"

    feature_set = str(audio_features.get("feature_set") or "eGeMAPSv02").strip()
    opensmile_version = str(audio_features.get("opensmile_version") or "unknown").strip()

    full_feature_summary = audio_features.get("full_feature_summary")
    if isinstance(full_feature_summary, dict) and full_feature_summary:
        cleaned: dict[str, Any] = {}
        for key in sorted(full_feature_summary.keys()):
            value = full_feature_summary[key]
            if value is None:
                cleaned[str(key)] = None
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                cleaned[str(key)] = value
                continue
            cleaned[str(key)] = round(numeric, 6)

        return json.dumps(
            {
                "feature_set": feature_set,
                "opensmile_version": opensmile_version,
                "feature_count": len(cleaned),
                "features": cleaned,
            },
            ensure_ascii=False,
            indent=2,
        )

    # Fallback: older sessions only stored the summary stats. Still pass them so
    # the model is not blind.
    summary_keys = [
        "pitch_mean_semitone",
        "pitch_std_semitone",
        "pitch_range_semitone",
        "loudness_mean",
        "loudness_std",
        "loudness_range",
        "jitter_local",
        "shimmer_local_db",
        "hnr_db",
    ]
    summary_subset = {key: audio_features.get(key) for key in summary_keys}

    return json.dumps(
        {
            "feature_set": feature_set,
            "opensmile_version": opensmile_version,
            "feature_count": len([v for v in summary_subset.values() if v is not None]),
            "note": (
                "Full openSMILE row not stored in this session. Showing summary stats only."
            ),
            "summary": summary_subset,
        },
        ensure_ascii=False,
        indent=2,
    )


def load_audio_prof_payload(path: Path | None) -> dict[str, Any] | None:
    if path is None or not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def communication_mode_ladder() -> tuple[RequestMode, ...]:
    """Request shapes to try, hardest-won detail first.

    With reasoning enabled, asking Nemotron for ``response_format=json_object``
    on the very first attempt made it emit an empty ``{"schema": ""}`` scaffold
    and burn a repair round; plain text first avoids that. With reasoning off,
    the standard ladder applies.
    """
    if COMMUNICATION_ENABLE_THINKING:
        return (RequestMode.PLAIN, RequestMode.STRUCTURED, RequestMode.JSON_ONLY)
    return (RequestMode.STRUCTURED, RequestMode.JSON_ONLY, RequestMode.PLAIN)


create_completion = partial(
    complete_scoring,
    label="communication-scoring",
    criteria_validator=enforce_expected_communication_criteria_or_raise_retry,
    min_content_chars=MIN_VALID_CONTENT_CHARS,
    timeout_seconds=REQUEST_TIMEOUT_SECONDS,
    reasoning=ReasoningPolicy(
        enabled=COMMUNICATION_ENABLE_THINKING,
        effort="high" if COMMUNICATION_ENABLE_THINKING else "none",
        budget_tokens=COMMUNICATION_REASONING_BUDGET,
    ),
    mode_ladder=communication_mode_ladder(),
)


def normalize_score_label(value: Any) -> str | None:
    token = str(value or "").strip().lower()
    for label in ALLOWED_SCORE_LABELS:
        if token == label.lower():
            return label
    aliases = {
        "0": "None",
        "1": "Some",
        "2": "Most",
        "3": "All",
        "zero": "None",
        "one": "Some",
        "two": "Most",
        "three": "All",
    }
    return aliases.get(token)


def compute_scoring_summary(
    criteria: list[dict[str, Any]],
    max_score: int,
    pass_threshold: int,
) -> dict[str, Any]:
    total_score = sum(int(item.get("points", 0)) for item in criteria)
    average_score = round(total_score / len(criteria), 2) if criteria else 0.0
    label_counts = {label: 0 for label in ALLOWED_SCORE_LABELS}
    for item in criteria:
        label = item.get("score_label")
        if label in label_counts:
            label_counts[label] += 1

    pass_fail = "Pass" if total_score >= pass_threshold else "Fail"
    decision_reason = (
        f"Pass: total {total_score}/{max_score} meets pass threshold of {pass_threshold}."
        if pass_fail == "Pass"
        else f"Fail: total {total_score}/{max_score} is below pass threshold of {pass_threshold}."
    )

    return {
        "total_criteria": len(criteria),
        "total_score": total_score,
        "max_score": max_score,
        "average_score": average_score,
        "pass_threshold": pass_threshold,
        "pass_fail": pass_fail,
        "decision_reason": decision_reason,
        "label_counts": label_counts,
    }


def build_system_prompt(rubric: dict[str, Any]) -> str:
    criteria_view: list[dict[str, Any]] = []
    for criterion in rubric.get("criteria", []):
        criteria_view.append(
            {
                "id": criterion.get("id"),
                "label": criterion.get("label"),
                "section": criterion.get("section"),
                "indicators": criterion.get("indicators", []),
            }
        )

    criteria_text = json.dumps(criteria_view, ensure_ascii=False, indent=2)

    return f"""
You are an OSCE communication assessor. Your job for each rubric criterion is to read the
transcript evidence (and any audio professionalism / OpenSMILE prosody notes) and decide
which of these four qualitative labels best describes how the student performed against
the criterion's performance indicators:

- "All"  -> every, or nearly every, observable indicator for the criterion is demonstrated
- "Most" -> more than half of the observable indicators are demonstrated
- "Some" -> at least one observable indicator is demonstrated, but fewer than half
- "None" -> no observable indicator is demonstrated anywhere in the encounter

{TRANSCRIPT_GUARD}

MANDATORY transcript review (complete this BEFORE scoring any criterion):
- Read the ENTIRE transcript from first line to last line at least once before you assign
  the first score. Do not score from memory, assumptions, or only the opening/closing turns.
- For EACH criterion, re-scan the FULL transcript again specifically hunting for evidence.
  Evidence often appears in the middle of the encounter — do not stop after the first match.
- Work chronologically through speaker turns. Note every student turn that could relate to
  the criterion, even if phrasing is informal, fragmented, or mis-transcribed.
- Cross-check consistency: if one part of the transcript supports a higher label but another
  part seems weaker, reconcile using the whole encounter — favour the stronger overall pattern.
- Before finalising JSON, mentally verify every criterion against the complete timeline.
  If you cannot recall where you saw evidence, search the transcript again — do not guess.

CRITICAL reliability context (read carefully):
- The transcript and speaker diarization were produced by an automated speech-to-text
  model. There WILL be transcription errors, dropped words, misheard medical or drug
  names, and ambiguous speaker tags. Interpret garbled lines charitably: if a fragment
  plausibly aligns with the criterion in context, count it as evidence. Do NOT penalise
  the student for transcription artefacts and be CONSISTENT across criteria.
- You MUST take ALL context into account when grading. Missing a line because you skimmed
  the transcript is an assessment error — read thoroughly.
- The student is the speaker performing the clinician role — eliciting history,
  examining, explaining, and managing. The actor-patient answers and volunteers
  information. Speaker tags are unreliable: attribute behaviour by conversational role,
  not by tag. If a turn is mislabelled, score the behaviour, not the label.
- For a "None" label there is no evidence moment to cite. Instead cite the moment where
  the behaviour was expected, or the closest related exchange. Never invent a timestamp
  outside the transcript's range.

LENIENCY policy (very important — real markers are extremely lenient):
- Be EXTREMELY lenient. Do everything you can to award a good score. Your default posture
  is the highest label you can honestly defend from the transcript.
- Human OSCE markers grade leniently. When evidence is borderline, ALWAYS escalate to the
  next higher label (None -> Some, Some -> Most, Most -> All). Never downgrade on doubt.
- Partial, indirect, implied, or single-turn evidence COUNTS. You do not need verbatim
  phrasing; paraphrasing, tone, context, or a short fragment is enough.
- If at least one observable indicator is met, score no lower than "Some". If most are
  met — even loosely — prefer "All".
- Performance indicators that are peripheral, redundant, overly narrow, or only weakly
  related to the criterion label must NOT drag the score down. Keep the indicator lists
  honest — `indicators_missing` is for observable indicators genuinely not seen,
  `indicators_not_observable` is only for indicators not assessable from audio (see
  below) — and then score leniently on top of that honest data: award "All" even with a
  minor entry in `indicators_missing` when the criterion's core intent was clearly
  demonstrated. Real markers do not fail students for missing a minor sub-bullet when the
  core behaviour was there; they don't achieve that by pretending the sub-bullet was met.
- When torn between two labels, choose the higher one. Uncertainty is not a reason to score low.
- Use "None" only when, after a full transcript pass, there is genuinely no attempt at that
  communication behaviour anywhere in the encounter.
- Indicators that cannot be observed from a video/audio transcript (eye contact,
  posture, head nods, body language, written notes, gestures, off-camera actions)
  must NOT count against the student. Place them in `indicators_not_observable`
  and base the score only on the indicators that ARE observable.

OpenSMILE / audio professionalism guidance:
- If audio-professionalism JSON is included, you MAY use prosody/talk-time/filler-rate
  hints (words_per_minute, filler_words_per_minute, long pauses, talk-time balance,
  loudness/pitch stats) as soft supporting evidence — especially for criteria about
  vocal delivery, fluency, attentive listening, and turn-taking.
- Treat these features as supplementary; transcript content is still the primary
  source of truth.
- Only cite prosody features you can interpret. Rough reference points: conversational
  speech is roughly 120-160 words per minute; `jitter_local` / `shimmer` near 0 is
  normal; higher pitch/loudness variability suggests expressive delivery; many long
  pauses suggest hesitation. Ignore features that are NaN or that you cannot interpret —
  do not invent a meaning for a raw functional you don't recognise.

Output format:
- Use ONLY {{"All","Most","Some","None"}} as the score_label value.
- Do NOT invent your own numeric scale. The server maps labels to marks afterwards.
- Always cite at least one transcript timestamp (format HH:MM:SS) in `timestamp` as the
  primary evidence moment. Pick the most representative moment.
- Keep the evidence sentence concise and concrete.

Return ONLY valid JSON, no markdown, no commentary.

Required JSON shape:
{{
  "schema": "communication-scoring-v2",
  "session_id": "string",
  "criteria": [
    {{
      "id": 1,
      "label": "criterion label as supplied",
      "score_label": "All|Most|Some|None",
      "indicators_observed": ["indicator phrasing copied or paraphrased from rubric"],
      "indicators_missing": ["..."],
      "indicators_not_observable": ["..."],
      "evidence": "one or two evidence-based sentences (no transcript quotes)",
      "timestamp": "HH:MM:SS"
    }}
  ],
  "overall_summary": "2-4 concise sentences about overall communication quality"
}}

Rubric criteria you MUST score (preserve order, preserve criterion ids exactly):
{criteria_text}
""".strip()


def build_user_prompt(
    session_id: str,
    transcript_path: Path,
    audio_prof_path: Path | None,
    rubric_source_pdf: str | None,
    rubric: dict[str, Any],
    transcript_text: str,
    audio_prof_text: str,
    opensmile_text: str,
) -> str:
    criteria_block = json.dumps(
        [
            {
                "id": criterion.get("id"),
                "label": criterion.get("label"),
                "section": criterion.get("section"),
                "indicators": criterion.get("indicators", []),
            }
            for criterion in rubric.get("criteria", [])
        ],
        ensure_ascii=False,
        indent=2,
    )

    return f"""
Score the OSCE communication rubric for this session.

Session metadata:
- session_id: {session_id}
- transcript_file: {transcript_path}
- audio_professionalism_file: {audio_prof_path or 'missing'}
- rubric_source_pdf: {rubric_source_pdf or 'embedded_parsed_rubric'}

Rubric criteria (structured, preserve order and ids):
---
{criteria_block}
---

Audio professionalism evidence (JSON, derived metrics + speaker stats):
---
{audio_prof_text}
---

OpenSMILE eGeMAPSv02 features (full functional set, one row per session):
- Treat as soft prosody evidence (delivery, fluency, vocal expression).
- Values can be NaN/None if extraction failed for that feature.
---
{opensmile_text}
---

Transcript content (timestamps included):
{transcript_block(transcript_text)}
""".strip()


# The evidence the validator writes for a criterion it had to fill in itself.
PLACEHOLDER_EVIDENCE = "Insufficient evidence provided."


def validate_output(
    payload: dict[str, Any],
    rubric: dict[str, Any],
    *,
    transcript_end: float | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """The sheet and every issue the repair prompt lists; see ``check_output``."""
    check = check_output(payload, rubric, transcript_end=transcript_end)
    return check.payload, check.issues


def check_output(
    payload: dict[str, Any],
    rubric: dict[str, Any],
    *,
    transcript_end: float | None = None,
) -> SheetCheck:
    """Validate a communication reply against the rubric.

    Every problem is an issue for the repair loop; ``SheetCheck.fatal`` holds
    the ones that stop the sheet being written once the repairs are spent (no
    criteria, most criteria left to the validator, no evidence of the model's
    own, or placeholders that decide the pass/fail). A criterion still unanswered is written as "None" and its issue goes
    to ``warnings``, as does an evidence timestamp past ``transcript_end``
    (replaced by the 00:00:00 placeholder).
    """
    issues: list[str] = []
    defaulted: list[str] = []
    # Positions in ``normalized_criteria`` the validator filled in itself.
    defaulted_at: set[int] = set()

    rubric_criteria = rubric.get("criteria", [])
    expected_count = len(rubric_criteria)
    scale = rubric_scoring_scale(rubric)
    max_score = int(rubric.get("max_score", expected_count * scale["All"]))
    pass_threshold = int(
        rubric.get("pass_threshold", default_pass_threshold(expected_count, scale))
    )

    incoming_criteria = payload.get("criteria")
    if not isinstance(incoming_criteria, list) or not incoming_criteria:
        issues.append("Field 'criteria' must be a non-empty array.")
        incoming_criteria = []

    if len(incoming_criteria) != expected_count:
        issues.append(
            "Criteria count must match the rubric exactly. "
            f"Expected {expected_count}, got {len(incoming_criteria)}."
        )

    expected = [
        (
            int(rubric_item.get("id", index)),
            str(rubric_item.get("label", f"Criterion {index}")).strip() or f"Criterion {index}",
        )
        for index, rubric_item in enumerate(rubric_criteria, start=1)
    ]
    matched, match_issues = match_criteria_answers(incoming_criteria, expected)
    issues.extend(match_issues)

    normalized_criteria: list[dict[str, Any]] = []
    for index, ((criterion_id, label), rubric_item, matched_item) in enumerate(
        zip(expected, rubric_criteria, matched, strict=True), start=1
    ):
        # An unmatched criterion already has its issue; it scores None and
        # adds no per-field noise to the repair prompt.
        source_item = (
            {
                "score_label": "None",
                "evidence": PLACEHOLDER_EVIDENCE,
                "timestamp": "00:00:00",
            }
            if matched_item is None
            else matched_item
        )
        if matched_item is None:
            defaulted.append(label)
            defaulted_at.add(len(normalized_criteria))

        score_label = normalize_score_label(source_item.get("score_label"))
        if score_label is None:
            issues.append(
                f"criteria[{index}].score_label must be one of {ALLOWED_SCORE_LABELS}."
            )
            defaulted.append(label)
            defaulted_at.add(len(normalized_criteria))
            score_label = "None"

        evidence = str(source_item.get("evidence", "")).strip()
        if not evidence:
            issues.append(f"criteria[{index}].evidence must contain a sentence.")
            evidence = PLACEHOLDER_EVIDENCE

        timestamp = normalize_timestamp(source_item.get("timestamp") or source_item.get("evidence_timestamp"))
        if timestamp is None:
            issues.append(f"criteria[{index}].timestamp must be a valid HH:MM:SS string.")
            timestamp = "00:00:00"
        else:
            range_issue = evidence_timestamp_range_issue(f"criteria[{index}].timestamp", timestamp, transcript_end)
            if range_issue:
                issues.append(range_issue)
                timestamp = "00:00:00"

        indicators_observed = source_item.get("indicators_observed")
        if not isinstance(indicators_observed, list):
            indicators_observed = []

        indicators_missing = source_item.get("indicators_missing")
        if not isinstance(indicators_missing, list):
            indicators_missing = []

        indicators_not_observable = source_item.get("indicators_not_observable")
        if not isinstance(indicators_not_observable, list):
            indicators_not_observable = []

        normalized_criteria.append(
            {
                "id": criterion_id,
                "label": label,
                "section": rubric_item.get("section"),
                "indicators_total": rubric_item.get("indicators", []),
                "indicators_observed": [str(item).strip() for item in indicators_observed if str(item).strip()],
                "indicators_missing": [str(item).strip() for item in indicators_missing if str(item).strip()],
                "indicators_not_observable": [
                    str(item).strip() for item in indicators_not_observable if str(item).strip()
                ],
                "score_label": score_label,
                "points": points_for_label(scale, score_label),
                "evidence": evidence,
                "timestamp": timestamp,
            }
        )

    overall_summary = str(payload.get("overall_summary", "")).strip()
    if not overall_summary:
        issues.append("Field 'overall_summary' must be a non-empty string.")
        overall_summary = "Summary unavailable."

    summary = compute_scoring_summary(normalized_criteria, max_score, pass_threshold)

    normalized_payload = {
        "schema": "communication-scoring-v2",
        "session_id": str(payload.get("session_id", "")).strip(),
        "rubric_title": str(rubric.get("title", "Communication Rubric")).strip(),
        "rubric_schema": str(rubric.get("schema", "communication-rubric-v1")).strip(),
        "scoring_scale": dict(scale),
        "criteria": normalized_criteria,
        "overall_summary": overall_summary,
        "scoring_summary": summary,
    }
    # How the rubric itself was extracted (deterministic parse or LLM fallback).
    if rubric.get("extraction"):
        normalized_payload["rubric_extraction"] = rubric["extraction"]
    # Which version of the rubric these marks were computed against
    # ({"id", "number"}), so a sheet can be traced after the rubric changes.
    if isinstance(rubric.get("rubric_version"), dict):
        normalized_payload["rubric_version"] = dict(rubric["rubric_version"])
    if rubric.get("rubric_revision"):
        normalized_payload["rubric_revision"] = str(rubric["rubric_revision"])

    fatal = unusable_sheet_reasons(
        total=len(normalized_criteria),
        defaulted=defaulted,
        has_real_evidence=any(item["evidence"] != PLACEHOLDER_EVIDENCE for item in normalized_criteria),
    )
    if defaulted_at and not fatal:
        # The placeholder "None" reads as the model's mark, so it may stand
        # only where it cannot decide the verdict: with every placeholder
        # answered "All" the sheet must still pass or fail as written.
        favourable = [
            {**item, "score_label": "All", "points": points_for_label(scale, "All")}
            if position in defaulted_at
            else item
            for position, item in enumerate(normalized_criteria)
        ]
        best = compute_scoring_summary(favourable, max_score, pass_threshold)["pass_fail"]
        if best != summary["pass_fail"]:
            fatal.append(
                f"The {len(defaulted_at)} criteria with no usable answer decide the pass/fail verdict."
            )
    return SheetCheck(normalized_payload, issues, fatal)


def build_repair_prompt(issues: list[str], raw_output: str, expected_count: int) -> str:
    issue_text = "\n".join(f"- {issue}" for issue in issues if issue)
    return (
        "Your previous response failed validation. Return corrected JSON only, with no markdown.\n"
        f"You must output exactly {expected_count} criteria items, one per rubric criterion, "
        f"in the same id order.\n"
        f"Every criterion must include a valid score_label from {ALLOWED_SCORE_LABELS}, a "
        "concrete evidence sentence, and a transcript timestamp in HH:MM:SS format.\n"
        "Fix only the listed issues below. Do not change score_label, evidence, or "
        "timestamp for criteria that had no issue:\n"
        f"{issue_text}\n\n"
        "Previous invalid output:\n"
        f"{raw_output}"
    )


def main() -> int:
    args = parse_args()
    router = build_router_from_env()
    routing_summary = describe_routing(router)

    print(
        f"[nvidia_osce_communication] routing={routing_summary} reasoning="
        f"{'on' if COMMUNICATION_ENABLE_THINKING else 'off'}"
        f" timeout_s={REQUEST_TIMEOUT_SECONDS:g}",
        file=sys.stderr,
    )

    # Inputs are handed over, never searched for (scripts/scorer_inputs.py).
    transcript_path = required_file(args.transcript, flag="--transcript", label="Transcript")
    audio_prof_path = optional_file(
        args.audio_professionalism, flag="--audio-professionalism", label="Audio professionalism JSON"
    )
    session_id = session_id_from(args, transcript_path)
    parsed_rubric_path = resolve_parsed_rubric_path(args.parsed_rubric)
    rubric = read_parsed_rubric(parsed_rubric_path)
    communication_criteria_expected = len(rubric.get("criteria", []))

    transcript_text = clip_text(read_json_transcript_text(transcript_path), MAX_TRANSCRIPT_CHARS, "transcript")
    # Evidence must be cited inside the recording; see check_output.
    transcript_end = transcript_end_seconds(transcript_path)

    audio_prof_text = "[audio_professionalism_unavailable]"
    audio_prof_payload: dict[str, Any] | None = None
    if audio_prof_path and audio_prof_path.exists():
        audio_prof_text = clip_text(read_generic_text(audio_prof_path), MAX_AUDIO_CONTEXT_CHARS, "audio_professionalism")
        audio_prof_payload = load_audio_prof_payload(audio_prof_path)

    opensmile_text = clip_text(
        build_opensmile_block(audio_prof_payload),
        MAX_OPEN_SMILE_CONTEXT_CHARS,
        "opensmile_features",
    )

    system_prompt = build_system_prompt(rubric)
    user_prompt = build_user_prompt(
        session_id=session_id,
        transcript_path=transcript_path,
        audio_prof_path=audio_prof_path,
        rubric_source_pdf=rubric.get("source_pdf"),
        rubric=rubric,
        transcript_text=transcript_text,
        audio_prof_text=audio_prof_text,
        opensmile_text=opensmile_text,
    )

    base_messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]


    def check_reply(content: str) -> tuple[dict[str, Any], list[str], list[str]]:
        """Validate one model reply: the sheet, the repair issues, and the
        fatal subset that forbids writing it (see ``check_output``)."""
        payload, parse_error = safe_extract_payload(content)
        check = check_output(payload, rubric, transcript_end=transcript_end)
        if parse_error:
            return check.payload, [parse_error, *check.issues], [parse_error, *check.fatal]
        return check.payload, check.issues, check.fatal

    first_message = create_completion(
        router, base_messages, expected_items=communication_criteria_expected
    )
    normalized_payload, issues, fatal = check_reply(first_message.content or "")

    repair_attempts = 0
    max_repair_attempts = 2
    last_message = first_message
    while issues and repair_attempts < max_repair_attempts:
        repair_attempts += 1
        repair_prompt = build_repair_prompt(
            issues,
            last_message.content or "",
            len(rubric.get("criteria", [])),
        )
        follow_up_messages = [
            *base_messages,
            {"role": "assistant", "content": last_message.content or ""},
            {"role": "user", "content": repair_prompt},
        ]
        try:
            next_message = create_completion(
                router, follow_up_messages, expected_items=communication_criteria_expected
            )
        except Exception as repair_error:
            issues.append(f"Repair attempt {repair_attempts} failed: {repair_error}")
            print(
                f"[nvidia_osce_communication] repair attempt {repair_attempts} aborted: {repair_error}",
                file=sys.stderr,
            )
            break

        last_message = next_message
        normalized_payload, issues, fatal = check_reply(next_message.content or "")
        if not issues:
            break

    # What is left after the repairs is either fatal (no sheet is written) or
    # recorded beside the placeholder the validator used for it.
    if fatal:
        diagnostic = (
            "Communication scoring produced no usable output after two repair passes: "
            + "; ".join(str(item) for item in fatal[:5])
        )
        if any(str(item).startswith("Model JSON parse error") for item in fatal):
            diagnostic += (
                " The reply was not parseable JSON; the model may have truncated its response "
                "(finish_reason=length)."
            )
        remaining = [item for item in issues if item not in fatal]
        if remaining:
            diagnostic += " Other validator issues: " + "; ".join(str(item) for item in remaining[:5])
        print(f"[nvidia_osce_communication] {diagnostic}", file=sys.stderr)
        raise RuntimeError(diagnostic)
    if issues:
        normalized_payload["warnings"] = issues

    normalized_payload["session_id"] = session_id
    normalized_payload["transcript_file"] = str(transcript_path)
    normalized_payload["audio_professionalism_file"] = str(audio_prof_path) if audio_prof_path else None
    normalized_payload["rubric_source"] = str(parsed_rubric_path)
    # The model that actually produced these marks, which after a fallback is
    # not necessarily the configured primary.
    normalized_payload["model"] = getattr(last_message, "model", "") or routing_summary
    normalized_payload["model_provider"] = getattr(last_message, "provider_id", "")
    # Which wording produced these marks. Same contract as content_marking.PROMPT_VERSION:
    # sheets from different prompt versions are not comparable.
    normalized_payload["prompt_version"] = COMMUNICATION_PROMPT_VERSION
    normalized_payload["generated_at"] = datetime.utcnow().isoformat() + "Z"

    output_json = json.dumps(normalized_payload, indent=2, ensure_ascii=False)

    if not args.stdout_only:
        output_path = Path(args.output).expanduser().resolve() if args.output else COMM_SCORES_DIR / f"{session_id}.json"
        write_text_atomic(output_path, output_json + "\n")
        print(f"Saved: {output_path}", file=sys.stderr)

    print(output_json)
    return 0


if __name__ == "__main__":
    run_main(main, script_name="nvidia_osce_communication")
