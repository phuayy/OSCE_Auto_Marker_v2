"""A validator placeholder must never decide the verdict.

A criterion the model never answered (or answered with no valid verdict) is
written as "No" / "None" and the sheet is kept with a warning. The workspace
shows no sheet warnings, so the examiner reads the placeholder as the model's
mark. When the placeholders are what make the student fail — the same sheet
with them answered favourably would pass — the pass/fail is the validator's,
not the model's, and the sheet must be refused (fatal) so the queue asks again.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

content_marking = importlib.import_module("content_marking")
communication = importlib.import_module("nvidia_osce_communication")


def _content_payload(answers):
    return {
        "criteria": answers,
        "keep_start_stop": {"keep": "Keep greeting.", "start": "Start summarising.", "stop": "Stop rushing."},
        "overall_summary": "Good.",
    }


def _answer(n, value):
    return {"id": n, "label": f"Criterion {n}", "value": value, "timestamp": "00:00:05", "reason": "Observed."}


RUBRIC = [{"label": f"Criterion {n}", "is_critical": False} for n in range(1, 7)]


def test_content_placeholders_that_turn_a_pass_into_a_fail_are_fatal():
    # 3 of 6 unanswered (not "more than half"); 2 Yes + 1 No answered.
    # As written: 2 Yes of 6 -> Fail. Had the three been Yes: 5 of 6 -> Pass.
    check = content_marking.check_output(
        _content_payload([_answer(1, "Yes"), _answer(2, "Yes"), _answer(3, "No")]), RUBRIC
    )
    assert content_marking.compute_scoring_summary(check.payload["criteria"])["pass_fail"] == "Fail"
    assert check.fatal, "the validator's placeholders decided a Fail and the sheet would be written"


def test_content_placeholders_that_do_not_change_the_verdict_stay_warnings():
    # 1 of 6 unanswered; 5 answered Yes -> Pass either way.
    check = content_marking.check_output(
        _content_payload([_answer(n, "Yes") for n in range(1, 6)]), RUBRIC
    )
    assert content_marking.compute_scoring_summary(check.payload["criteria"])["pass_fail"] == "Pass"
    assert not check.fatal
    assert check.issues


def test_content_placeholder_in_an_already_failing_sheet_stays_a_warning():
    # Answered: 1 Yes, 4 No; one unanswered. Fail whatever it would have been.
    check = content_marking.check_output(
        _content_payload([_answer(1, "Yes")] + [_answer(n, "No") for n in range(2, 6)]), RUBRIC
    )
    assert content_marking.compute_scoring_summary(check.payload["criteria"])["pass_fail"] == "Fail"
    assert not check.fatal


def _comm_rubric(count=4):
    return {
        "title": "Comm",
        "criteria": [{"id": n, "label": f"C{n}", "indicators": ["i"]} for n in range(1, count + 1)],
        "scoring_scale": {"All": 3, "Most": 2, "Some": 1, "None": 0},
        "max_score": 3 * count,
        "pass_threshold": 7,
    }


def _comm_answer(n, label):
    return {"id": n, "label": f"C{n}", "score_label": label, "evidence": "Said hello.", "timestamp": "00:00:05",
            "indicators_observed": [], "indicators_missing": [], "indicators_not_observable": []}


def test_communication_placeholders_that_turn_a_pass_into_a_fail_are_fatal():
    # 2 of 4 unanswered (half, not more). Answered: All + All = 6 < 7 -> Fail.
    # With the two answered "All" it would be 12 -> Pass.
    payload = {"criteria": [_comm_answer(1, "All"), _comm_answer(2, "All")], "overall_summary": "ok"}
    check = communication.check_output(payload, _comm_rubric())
    assert check.payload["scoring_summary"]["pass_fail"] == "Fail"
    assert check.fatal, "the validator's 'None' placeholders decided a Fail and the sheet would be written"


def test_communication_placeholder_that_does_not_change_the_verdict_stays_a_warning():
    payload = {"criteria": [_comm_answer(n, "All") for n in range(1, 4)], "overall_summary": "ok"}
    check = communication.check_output(payload, _comm_rubric())
    assert check.payload["scoring_summary"]["pass_fail"] == "Pass"
    assert not check.fatal
