"""A model's answer is scored against the criterion it names, never its position.

Audit finding H5: the content validator mapped the model's i-th answer onto the
rubric's i-th criterion and then overwrote the answer's label with the rubric's.
A reply that listed the criteria in another order therefore moved a critical
"No" onto a different criterion, reported no issue, and the student passed.

The contract these tests pin, for the content and the communication scorer
alike: every answer carries the id of the criterion it answers (the prompt
hands the ids out), its label must agree with that criterion, and anything that
does not identify exactly one criterion is a validation issue, which is what
drives the repair loop. Nothing is remapped silently.
"""
from __future__ import annotations

import importlib
import json
import runpy
import sys
from pathlib import Path
from typing import Any

import pytest

from app.llm.router import LLMRouter
from app.llm.routing import LLMTarget, RetryPolicy, RoutingConfig
from tests.test_llm_router import ScriptedProvider
from tests.test_panel_adjudicator import CASE_STUDY_TEXT, LABELS, TRANSCRIPT

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

RUBRIC = [
    {"label": "Washes hands", "is_critical": True},
    {"label": "Takes history", "is_critical": False},
]
FEEDBACK = {
    "keep_start_stop": {"keep": "Good rapport.", "start": "Wash hands.", "stop": "Interrupting."},
    "overall_summary": "ok",
}


def _import(name: str):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module(name)


def _content():
    return _import("content_marking")


def _answer(label: str | None, value: str, reason: str, *, id: Any = None) -> dict[str, Any]:
    item: dict[str, Any] = {"value": value, "reason": reason, "timestamp": "00:00:05"}
    if label is not None:
        item["label"] = label
    if id is not None:
        item["id"] = id
    return item


def _verdicts(sheet: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {item["label"]: (item["value"], item["reason"]) for item in sheet["criteria"]}


# --- content marking ----------------------------------------------------------


def test_a_reordered_reply_with_ids_is_scored_against_the_criteria_it_names() -> None:
    cm = _content()
    payload = {
        "criteria": [
            _answer("Takes history", "Yes", "asked", id=2),
            _answer("Washes hands", "No", "never washed", id=1),
        ],
        **FEEDBACK,
    }

    sheet, issues = cm.validate_output(payload, RUBRIC)

    assert issues == []
    assert _verdicts(sheet) == {"Washes hands": ("No", "never washed"), "Takes history": ("Yes", "asked")}
    assert [item["label"] for item in sheet["criteria"]] == ["Washes hands", "Takes history"]
    assert cm.compute_scoring_summary(sheet["criteria"])["pass_fail"] == "Fail"


def test_the_audit_repro_without_ids_is_matched_by_label_and_fails() -> None:
    """probe6.py verbatim: no ids, reordered, each answer labelled correctly."""
    cm = _content()
    payload = {
        "criteria": [
            _answer("Takes history", "Yes", "asked"),
            _answer("Washes hands", "No", "never washed"),
        ],
        **FEEDBACK,
    }

    sheet, issues = cm.validate_output(payload, RUBRIC)

    assert issues == []
    assert _verdicts(sheet)["Washes hands"] == ("No", "never washed")
    assert cm.compute_scoring_summary(sheet["criteria"])["pass_fail"] == "Fail"


def test_an_id_that_disagrees_with_its_label_is_an_issue_not_a_verdict() -> None:
    """Numbered by position after reordering: which criterion the model meant
    is unknowable, so neither verdict may be credited to either criterion."""
    cm = _content()
    payload = {
        "criteria": [
            _answer("Takes history", "Yes", "asked", id=1),
            _answer("Washes hands", "No", "never washed", id=2),
        ],
        **FEEDBACK,
    }

    sheet, issues = cm.validate_output(payload, RUBRIC)

    assert any("Takes history" in issue and "Washes hands" in issue for issue in issues)
    assert _verdicts(sheet)["Washes hands"][1] != "asked"
    assert _verdicts(sheet)["Takes history"][1] != "never washed"


def test_an_answer_that_names_no_criterion_is_an_issue() -> None:
    cm = _content()
    payload = {
        "criteria": [
            _answer(None, "Yes", "asked"),
            _answer("Something else entirely", "No", "never washed"),
        ],
        **FEEDBACK,
    }

    _sheet, issues = cm.validate_output(payload, RUBRIC)

    assert issues
    assert any("Washes hands" in issue for issue in issues)
    assert any("Takes history" in issue for issue in issues)


def test_two_answers_for_one_criterion_is_an_issue() -> None:
    cm = _content()
    payload = {
        "criteria": [
            _answer("Washes hands", "Yes", "washed", id=1),
            _answer("Washes hands", "No", "never washed", id=1),
        ],
        **FEEDBACK,
    }

    sheet, issues = cm.validate_output(payload, RUBRIC)

    assert any("Washes hands" in issue for issue in issues)
    assert any("Takes history" in issue for issue in issues)
    assert _verdicts(sheet)["Washes hands"][1] not in {"washed", "never washed"}


def test_the_prompt_hands_out_the_ids_the_reply_must_echo() -> None:
    cm = _content()
    for prompt in (
        cm.build_system_prompt(RUBRIC),
        cm.build_user_prompt(
            session_id="s",
            transcript_path=Path("t.json"),
            case_study_path=Path("c.pdf"),
            rubric_criteria=RUBRIC,
            transcript_text="t",
            case_study_context_text="c",
            rubric_section_text="r",
        ),
    ):
        assert '"id": 1' in prompt and '"id": 2' in prompt


def test_a_written_sheet_revalidates_to_itself() -> None:
    """The adjudicator re-validates every marker sheet it is handed; a sheet the
    validator wrote must come back unchanged and issue-free."""
    cm = _content()
    payload = {
        "criteria": [
            _answer("Takes history", "Yes", "asked", id=2),
            _answer("Washes hands", "No", "never washed", id=1),
        ],
        **FEEDBACK,
    }
    sheet, _ = cm.validate_output(payload, RUBRIC)

    again, issues = cm.validate_output(json.loads(json.dumps(sheet)), RUBRIC)

    assert issues == []
    assert again["criteria"] == sheet["criteria"]


# --- the assessor's repair loop, end to end -----------------------------------


@pytest.fixture
def assessor(monkeypatch) -> dict[str, Any]:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    for name in ("content_marking", "scorer_checkpoint", "case_study_rubric", "nvidia_osce_assessor"):
        sys.modules.pop(name, None)
    return runpy.run_path(str(SCRIPTS / "nvidia_osce_assessor.py"), run_name="assessor_under_test")


def _assessor_reply(items: list[tuple[int, str, str]]) -> str:
    return json.dumps({
        "criteria": [
            {"id": cid, "label": label, "is_critical": cid == 1, "value": value,
             "timestamp": "00:01:00", "reason": f"{label}: {value}"}
            for cid, label, value in items
        ],
        **FEEDBACK,
    })


def test_a_mislabelled_reply_is_repaired_before_the_student_is_passed(tmp_path: Path, assessor, monkeypatch) -> None:
    transcript = tmp_path / "s1" / "s1.json"
    transcript.parent.mkdir()
    transcript.write_text(json.dumps(TRANSCRIPT), encoding="utf-8")
    case = tmp_path / "case.txt"
    case.write_text(CASE_STUDY_TEXT, encoding="utf-8")
    output = tmp_path / "scores" / "s1.json"

    # First reply: reordered, but numbered by position, so the critical "No"
    # sits under id 3. Second reply: the same verdicts with the right ids.
    first = _assessor_reply([(1, LABELS[1], "Yes"), (2, LABELS[2], "Yes"), (3, LABELS[0], "No")])
    second = _assessor_reply([(2, LABELS[1], "Yes"), (3, LABELS[2], "Yes"), (1, LABELS[0], "No")])
    provider = ScriptedProvider("deepseek", [first, second])
    fast = RetryPolicy(max_attempts_per_mode=1, initial_backoff_seconds=0.0, max_backoff_seconds=0.0, jitter_ratio=0.0)
    router = LLMRouter(
        {"deepseek": provider},
        RoutingConfig(primary=LLMTarget("deepseek", "deepseek-chat"), retry=fast),
        sleep=lambda _seconds: None,
    )
    assessor["main"].__globals__["build_router_from_env"] = lambda: router
    monkeypatch.setattr(sys, "argv", [
        "nvidia_osce_assessor.py", "--session-id", "s1", "--transcript", str(transcript),
        "--case-study", str(case), "--output", str(output),
    ])

    assert assessor["main"]() == 0

    sheet = json.loads(output.read_text(encoding="utf-8"))
    assert len(provider.calls) == 2
    assert "warnings" not in sheet
    assert sheet["criteria"][0]["label"] == LABELS[0]
    assert sheet["criteria"][0]["value"] == "No"
    assert sheet["scoring_summary"]["pass_fail"] == "Fail"


# --- communication scoring ----------------------------------------------------


def _communication_rubric() -> dict[str, Any]:
    return {
        "title": "R",
        "schema": "communication-rubric-v1",
        "criteria": [
            {"id": 1, "label": "Opens the consultation", "indicators": []},
            {"id": 2, "label": "Closes the consultation", "indicators": []},
        ],
    }


def _communication_answer(cid: Any, label: str | None, score_label: str) -> dict[str, Any]:
    item: dict[str, Any] = {"score_label": score_label, "evidence": f"{score_label} evidence", "timestamp": "00:00:05"}
    if cid is not None:
        item["id"] = cid
    if label is not None:
        item["label"] = label
    return item


def _communication_payload(*items: dict[str, Any]) -> dict[str, Any]:
    return {"session_id": "s", "criteria": list(items), "overall_summary": "ok"}


def test_a_reordered_communication_reply_is_scored_by_id() -> None:
    scorer = _import("nvidia_osce_communication")
    payload = _communication_payload(
        _communication_answer(2, "Closes the consultation", "None"),
        _communication_answer(1, "Opens the consultation", "All"),
    )

    sheet, issues = scorer.validate_output(payload, _communication_rubric())

    assert issues == []
    assert [(c["id"], c["label"], c["score_label"]) for c in sheet["criteria"]] == [
        (1, "Opens the consultation", "All"),
        (2, "Closes the consultation", "None"),
    ]


def test_a_communication_id_that_disagrees_with_its_label_is_an_issue() -> None:
    scorer = _import("nvidia_osce_communication")
    payload = _communication_payload(
        _communication_answer(1, "Closes the consultation", "None"),
        _communication_answer(2, "Opens the consultation", "All"),
    )

    sheet, issues = scorer.validate_output(payload, _communication_rubric())

    assert any("Closes the consultation" in issue and "Opens the consultation" in issue for issue in issues)
    assert sheet["criteria"][0]["evidence"] != "None evidence"


def test_a_communication_answer_that_names_no_criterion_is_an_issue() -> None:
    scorer = _import("nvidia_osce_communication")
    payload = _communication_payload(
        _communication_answer(None, None, "All"),
        _communication_answer(None, None, "None"),
    )

    _sheet, issues = scorer.validate_output(payload, _communication_rubric())

    assert any("Opens the consultation" in issue for issue in issues)
    assert any("Closes the consultation" in issue for issue in issues)


# --- panel adjudication -------------------------------------------------------


def test_a_dispute_resolved_twice_is_an_issue_not_the_last_answer() -> None:
    """Resolutions are keyed by the index the adjudicator was asked about, so
    they cannot be misplaced; but two contradicting answers for one index must
    not be settled by whichever came last."""
    cm = _content()
    disputes = [{"index": 2, "positions": [{"letter": "A"}, {"letter": "B"}]}]
    payload = {"resolutions": [
        {"index": 2, "value": "Yes", "timestamp": "00:01:00", "reason": "r1", "sided_with": "A"},
        {"index": 2, "value": "No", "timestamp": "00:01:00", "reason": "r2", "sided_with": "B"},
    ]}

    resolutions, issues = cm.validate_adjudication_output(payload, disputes)

    assert 2 not in resolutions
    assert any("2" in issue for issue in issues)
