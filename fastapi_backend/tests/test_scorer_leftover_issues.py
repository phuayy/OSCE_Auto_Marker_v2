"""What a scorer does with an issue the repairs did not fix.

Two kinds of leftover. A sheet that is not the model's marks — no criteria,
most of them filled in by the validator, no evidence of the model's own, or a
critical criterion with no verdict (the validator's placeholder "No" would
fail the student by itself) — is refused, and the queue's retry asks again.
Anything else is written, each placeholder beside its issue in ``warnings``:
an unanswered non-critical criterion is "No" / "None", feedback the quote
heuristic dislikes stays as written, and an evidence timestamp the recording
never reached becomes the 00:00:00 placeholder.

Both scorers used to refuse the whole sheet over any leftover at all, with an
error that blamed a truncated response; and neither checked that a cited
moment lies inside the recording, so a model citing 01:15:00 of a 30 s clip
was taken at its word.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from scorer_checkpoint import CheckpointMessage  # noqa: E402

from app.core.scorer_utils import (  # noqa: E402
    EVIDENCE_TIMESTAMP_TOLERANCE_SECONDS,
    evidence_timestamp_range_issue,
    transcript_end_seconds,
)

TRANSCRIPT = {
    "schema": "whisperx-segments-v1",
    "segments": [
        {"id": 0, "start": 0.0, "end": 12.0, "speaker": "SPEAKER_00", "text": "Hello, I'm the pharmacist."},
        {"id": 1, "start": 12.0, "end": 30.0, "speaker": "SPEAKER_01", "text": "Hi, I have a headache."},
    ],
}


def _content_reply(criteria: list[dict[str, Any]], **feedback: str) -> str:
    return json.dumps(
        {
            "criteria": criteria,
            "keep_start_stop": {"keep": "Keep greeting.", "start": "Start summarising.", "stop": "Stop rushing.", **feedback},
            "overall_summary": "Good.",
        }
    )


def _answer(number: int, *, value: str = "Yes", timestamp: str = "00:00:05") -> dict[str, Any]:
    return {"id": number, "label": f"Criterion {number}", "value": value, "timestamp": timestamp, "reason": "Observed."}


def _criteria(critical: set[int] = frozenset(), count: int = 5) -> list[dict[str, Any]]:
    return [{"label": f"Criterion {n}", "is_critical": n in critical} for n in range(1, count + 1)]


@pytest.fixture
def assessor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    transcript = tmp_path / "t.json"
    transcript.write_text(json.dumps(TRANSCRIPT), encoding="utf-8")
    case = tmp_path / "case.pdf"
    case.write_bytes(b"%PDF-1.4")
    output = tmp_path / "scores" / "s1.json"
    output.parent.mkdir()
    module = importlib.import_module("nvidia_osce_assessor")
    monkeypatch.setattr(module, "build_router_from_env", lambda: object())
    monkeypatch.setattr(module, "describe_routing", lambda router: "test-routing")
    monkeypatch.setattr(
        sys, "argv",
        ["assessor", "--transcript", str(transcript), "--case-study", str(case), "--output", str(output), "--session-id", "s1"],
    )

    def configure(criteria: list[dict[str, Any]], replies: list[str]):
        rubric = SimpleNamespace(criteria=criteria, context_text="c", rubric_section_text="r", method="deterministic",
                                 extraction={"method": "deterministic"}, source="cache")
        monkeypatch.setattr(module, "load_case_study_rubric", lambda *a, **k: rubric)
        calls: list[int] = []

        def fake(router, messages, expected_items=None):
            calls.append(1)
            return CheckpointMessage(replies[min(len(calls), len(replies)) - 1], model="m", provider_id="p")

        monkeypatch.setattr(module, "create_completion", fake)
        return calls

    return SimpleNamespace(module=module, output=output, configure=configure)


# --- D5: content -------------------------------------------------------------


def test_a_non_critical_criterion_never_answered_is_written_as_no_with_a_warning(assessor) -> None:
    calls = assessor.configure(_criteria(), [_content_reply([_answer(n) for n in range(1, 5)])])

    assert assessor.module.main() == 0

    assert len(calls) == 3, "the repairs still run"
    sheet = json.loads(assessor.output.read_text())
    assert sheet["criteria"][4]["value"] == "No"
    assert any("Criterion 5" in warning for warning in sheet["warnings"])
    assert sheet["scoring_summary"]["yes_count"] == 4


def test_feedback_the_quote_heuristic_dislikes_is_kept_with_a_warning(assessor) -> None:
    reply = _content_reply(
        [_answer(n) for n in range(1, 6)],
        start="Start confirming when the pain began, e.g. 'since 10:30 this morning'.",
    )
    assessor.configure(_criteria(), [reply])

    assert assessor.module.main() == 0

    sheet = json.loads(assessor.output.read_text())
    assert "10:30" in sheet["keep_start_stop"]["start"]
    assert any("keep_start_stop.start" in warning for warning in sheet["warnings"])
    assert sheet["scoring_summary"]["pass_fail"] == "Pass"


def test_a_critical_criterion_never_answered_refuses_the_sheet(assessor) -> None:
    assessor.configure(_criteria(critical={5}), [_content_reply([_answer(n) for n in range(1, 5)])])

    with pytest.raises(RuntimeError) as raised:
        assessor.module.main()

    message = str(raised.value)
    assert "Critical criterion 5" in message
    assert "truncat" not in message, "a validation failure must not be blamed on truncation"
    assert not assessor.output.exists()


def test_a_critical_criterion_with_no_verdict_refuses_the_sheet(assessor) -> None:
    answers = [_answer(n) for n in range(1, 5)] + [_answer(5, value="Partly")]
    assessor.configure(_criteria(critical={5}), [_content_reply(answers)])

    with pytest.raises(RuntimeError, match="Critical criterion 5"):
        assessor.module.main()
    assert not assessor.output.exists()


def test_a_sheet_mostly_left_to_the_validator_is_refused(assessor) -> None:
    assessor.configure(_criteria(), [_content_reply([_answer(1), _answer(2)])])

    with pytest.raises(RuntimeError, match="3 of 5 criteria have no usable answer"):
        assessor.module.main()
    assert not assessor.output.exists()


def test_an_unparseable_reply_still_says_it_may_be_truncated(assessor) -> None:
    assessor.configure(_criteria(), ['{"criteria": [{"id": 1, "label": "Crit'])

    with pytest.raises(RuntimeError, match="no usable output") as raised:
        assessor.module.main()
    assert "truncated" in str(raised.value)


# --- A6a: evidence inside the recording ---------------------------------------


def test_the_transcript_ends_at_its_latest_segment(tmp_path: Path) -> None:
    path = tmp_path / "t.json"
    path.write_text(json.dumps(TRANSCRIPT), encoding="utf-8")
    assert transcript_end_seconds(path) == 30.0
    path.write_text("not json", encoding="utf-8")
    assert transcript_end_seconds(path) is None
    path.write_text(json.dumps({"segments": [{"text": "untimed"}]}), encoding="utf-8")
    assert transcript_end_seconds(path) is None


def test_a_moment_past_the_end_is_an_issue_and_a_moment_within_the_tolerance_is_not() -> None:
    assert evidence_timestamp_range_issue("t", "00:00:30", 30.0) is None
    assert evidence_timestamp_range_issue("t", "00:00:35", 30.0) is None
    assert EVIDENCE_TIMESTAMP_TOLERANCE_SECONDS == 5.0
    issue = evidence_timestamp_range_issue("criteria[1] timestamp", "00:00:36", 30.0)
    assert issue and "00:00:30" in issue and "00:00:36" in issue
    assert evidence_timestamp_range_issue("t", "01:15:00", None) is None


def test_evidence_after_the_recording_goes_back_for_repair_then_is_blanked(assessor) -> None:
    criteria = _criteria(critical={1}, count=3)
    reply = _content_reply([_answer(n, timestamp="01:15:00") for n in range(1, 4)])
    calls = assessor.configure(criteria, [reply])

    assert assessor.module.main() == 0

    assert len(calls) == 3, "an out-of-range timestamp must be sent back for repair"
    sheet = json.loads(assessor.output.read_text())
    assert [c["timestamp"] for c in sheet["criteria"]] == ["00:00:00"] * 3
    assert sum("after the end of the recording" in warning for warning in sheet["warnings"]) == 3


def test_a_repair_that_cites_a_real_moment_leaves_no_warning(assessor) -> None:
    criteria = _criteria(count=3)
    bad = _content_reply([_answer(1, timestamp="00:40:00"), _answer(2), _answer(3)])
    good = _content_reply([_answer(1, timestamp="00:00:20"), _answer(2), _answer(3)])
    calls = assessor.configure(criteria, [bad, good])

    assert assessor.module.main() == 0

    assert len(calls) == 2
    sheet = json.loads(assessor.output.read_text())
    assert sheet["criteria"][0]["timestamp"] == "00:00:20"
    assert "warnings" not in sheet


# --- communication -------------------------------------------------------------

COMM_RUBRIC = {
    "title": "R",
    "schema": "communication-rubric-v1",
    "scoring_scale": {"All": 3, "Most": 2, "Some": 1, "None": 0},
    "max_score": 12,
    "pass_threshold": 7,
    "criteria": [{"id": n, "label": f"Skill {n}", "indicators": []} for n in range(1, 5)],
}


def _comm_answer(number: int, *, timestamp: str = "00:00:05") -> dict[str, Any]:
    return {"id": number, "label": f"Skill {number}", "score_label": "All", "evidence": "Seen.", "timestamp": timestamp}


@pytest.fixture
def communication(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    transcript = tmp_path / "t.json"
    transcript.write_text(json.dumps(TRANSCRIPT), encoding="utf-8")
    rubric = tmp_path / "rubric.json"
    rubric.write_text(json.dumps(COMM_RUBRIC), encoding="utf-8")
    output = tmp_path / "comm.json"
    module = importlib.import_module("nvidia_osce_communication")
    monkeypatch.setattr(module, "build_router_from_env", lambda: object())
    monkeypatch.setattr(module, "describe_routing", lambda router: "test-routing")
    monkeypatch.setattr(
        sys, "argv",
        ["comm", "--transcript", str(transcript), "--parsed-rubric", str(rubric), "--output", str(output), "--session-id", "s1"],
    )

    def configure(reply: dict[str, Any]):
        calls: list[int] = []

        def fake(router, messages, expected_items=None):
            calls.append(1)
            return CheckpointMessage(json.dumps(reply), model="m", provider_id="p")

        monkeypatch.setattr(module, "create_completion", fake)
        return calls

    return SimpleNamespace(module=module, output=output, configure=configure)


def test_a_communication_criterion_never_answered_is_written_as_none_with_a_warning(communication) -> None:
    calls = communication.configure({"criteria": [_comm_answer(n) for n in range(1, 4)], "overall_summary": "ok"})

    assert communication.module.main() == 0

    assert len(calls) == 3
    sheet = json.loads(communication.output.read_text())
    assert sheet["criteria"][3]["score_label"] == "None"
    assert any("Skill 4" in warning for warning in sheet["warnings"])


def test_a_communication_reply_mostly_unanswered_is_refused(communication) -> None:
    communication.configure({"criteria": [_comm_answer(1)], "overall_summary": "ok"})

    with pytest.raises(RuntimeError, match="3 of 4 criteria have no usable answer") as raised:
        communication.module.main()
    assert "truncat" not in str(raised.value)
    assert not communication.output.exists()


def test_communication_evidence_after_the_recording_is_repaired_then_blanked(communication) -> None:
    calls = communication.configure(
        {"criteria": [_comm_answer(n, timestamp="00:05:00") for n in range(1, 5)], "overall_summary": "ok"}
    )

    assert communication.module.main() == 0

    assert len(calls) == 3
    sheet = json.loads(communication.output.read_text())
    assert {c["timestamp"] for c in sheet["criteria"]} == {"00:00:00"}
    assert any("after the end of the recording" in warning for warning in sheet["warnings"])


# --- the panel adjudicator reads such a sheet back ------------------------------


def test_the_adjudicator_accepts_a_marker_sheet_written_with_warnings(assessor, tmp_path: Path) -> None:
    reply = _content_reply(
        [_answer(n) for n in range(1, 6)],
        start="Start confirming when the pain began, e.g. 'since 10:30 this morning'.",
    )
    assessor.configure(_criteria(), [reply])
    assert assessor.module.main() == 0

    adjudicator = importlib.import_module("osce_panel_adjudicator")
    marker, normalised = adjudicator.load_marker_sheet(assessor.output, _criteria())
    assert normalised["warnings"]
    assert len(normalised["criteria"]) == 5


def test_a_crash_after_the_repairs_with_only_warnings_left_writes_the_sheet_on_resume(assessor, monkeypatch) -> None:
    """A checkpoint at the repair limit is terminal only when the sheet was
    unusable; one left with warnings is a sheet waiting to be written."""
    calls = assessor.configure(_criteria(), [_content_reply([_answer(n) for n in range(1, 5)])])
    real_write = assessor.module.write_text_atomic

    def crash(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(assessor.module, "write_text_atomic", crash)
    with pytest.raises(KeyboardInterrupt):
        assessor.module.main()
    assert len(calls) == 3

    monkeypatch.setattr(assessor.module, "write_text_atomic", real_write)
    calls.clear()
    assert assessor.module.main() == 0
    assert calls == [], "the resumed run must write the sheet, not ask the model again"
    assert json.loads(assessor.output.read_text())["criteria"][4]["value"] == "No"


def test_a_transcript_whose_segments_carry_no_time_turns_the_range_check_off(tmp_path: Path) -> None:
    # Normalisation writes 0.0 for a segment the engine gave no time.
    path = tmp_path / "t.json"
    path.write_text(json.dumps({"segments": [{"start": 0.0, "end": 0.0, "text": "untimed"}]}), encoding="utf-8")
    assert transcript_end_seconds(path) is None
