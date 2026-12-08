"""A communication pass mark has to be able to fail someone.

Every criterion scores at least what 'None' is worth, so no sheet totals less
than criteria x None. A pass mark at or under that floor passes every student:
the sheet still says "Pass", with a reason that reads like a judgement, but the
verdict no longer depends on anything the student did. The rubric module
already refuses the other two rubrics that cannot separate anyone (a scale with
All == None, a pass mark above the maximum); these tests pin the third, for an
explicit pass mark and for the automatic one alike.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

from app.domain.communication_rubric import RubricValidationError, validate_edited_rubric

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

NONE_WORTH_ONE = {"All": 3, "Most": 2, "Some": 1, "None": 1}
NONE_WORTH_HALF = {"All": 4, "Most": 3, "Some": 2, "None": 2}


def _scorer():
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    return importlib.import_module("nvidia_osce_communication")


def edited(count: int, **overrides) -> dict:
    raw = {
        "title": "My rubric",
        "criteria": [{"label": f"Label {i}", "indicators": ["x"]} for i in range(1, count + 1)],
    }
    raw.update(overrides)
    return raw


def issues_of(raw: dict) -> list[str]:
    with pytest.raises(RubricValidationError) as info:
        validate_edited_rubric(raw)
    return info.value.issues


def weakest_student(rubric: dict) -> dict:
    """The scorer's summary for a student who scored None on every criterion."""
    payload = {
        "session_id": "s",
        "criteria": [
            {"id": c["id"], "score_label": "None", "evidence": "e", "timestamp": "00:00:05"}
            for c in rubric["criteria"]
        ],
        "overall_summary": "ok",
    }
    sheet, _ = _scorer().validate_output(payload, rubric)
    return sheet["scoring_summary"]


@pytest.mark.parametrize(
    ("scale", "threshold"),
    [(None, 0), (NONE_WORTH_ONE, 3)],
    ids=["zero-on-the-default-scale", "the-floor-when-none-is-worth-a-point"],
)
def test_a_pass_mark_every_student_clears_is_refused(scale, threshold) -> None:
    raw = edited(3, pass_threshold=threshold)
    if scale is not None:
        raw["scoring_scale"] = scale
    issues = issues_of(raw)
    assert any("lowest possible score" in issue for issue in issues), issues


@pytest.mark.parametrize(
    ("scale", "threshold"),
    [(None, 1), (NONE_WORTH_ONE, 4)],
    ids=["one-on-the-default-scale", "one-above-the-floor"],
)
def test_the_lowest_pass_mark_that_can_fail_someone_is_accepted(scale, threshold) -> None:
    raw = edited(3, pass_threshold=threshold)
    if scale is not None:
        raw["scoring_scale"] = scale
    rubric = validate_edited_rubric(raw)
    assert rubric["pass_threshold"] == threshold
    assert weakest_student(rubric)["pass_fail"] == "Fail"


def test_the_automatic_pass_mark_fails_someone_when_none_is_worth_points() -> None:
    rubric = validate_edited_rubric(edited(7, scoring_scale=NONE_WORTH_HALF))
    # Halfway from the floor (7 x 2) to the maximum (7 x 4), rounded up.
    assert rubric["pass_threshold"] == 21
    assert weakest_student(rubric)["pass_fail"] == "Fail"


def test_the_scorer_applies_the_same_automatic_pass_mark_to_a_rubric_that_stores_none() -> None:
    rubric = validate_edited_rubric(edited(7, scoring_scale=NONE_WORTH_HALF))
    del rubric["pass_threshold"]
    summary = weakest_student(rubric)
    assert summary["pass_threshold"] == 21
    assert summary["pass_fail"] == "Fail"


def test_the_canonical_rubric_keeps_its_published_pass_mark() -> None:
    assert validate_edited_rubric(edited(7))["pass_threshold"] == 11
    assert validate_edited_rubric(edited(5))["pass_threshold"] == 8
