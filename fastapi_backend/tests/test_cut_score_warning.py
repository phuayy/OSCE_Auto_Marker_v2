"""A cut score the case study prints, when it is not the one the sheet used.

Content always passes at half of the criteria. A case study that prints
another cut score keeps that verdict, but the sheet has to say so; a printed
score that agrees, or that cannot be read for certain, says nothing.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests import test_panel_adjudicator as panel_case
from tests.test_panel_adjudicator import adjudicator  # noqa: F401 - a fixture
from tests.test_scorer_leftover_issues import _answer, _content_reply, _criteria, assessor  # noqa: F401 - a fixture

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import case_study_rubric  # noqa: E402


def _sheet(assessor: Any, tail: str, *, count: int = 8, yes: int = 4) -> dict[str, Any]:  # noqa: F811
    criteria = _criteria(count=count)
    replies = [_content_reply([_answer(n, value="Yes" if n <= yes else "No") for n in range(1, count + 1)])]
    assessor.configure(criteria, replies)
    listed = "\n".join(f"{n}. Criterion {n}" for n in range(1, count + 1))
    rubric = SimpleNamespace(
        criteria=criteria, context_text="c", rubric_section_text=f"Analytical Checklist\n{listed}\n{tail}",
        method="deterministic", extraction={"method": "deterministic"}, source="cache",
    )
    assessor.module.load_case_study_rubric = lambda *a, **k: rubric
    assert assessor.module.main() == 0
    return json.loads(assessor.output.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("tail", "printed"),
    [
        ("Cut Score: 6/8", "6 of 8"),
        ("Cut Score: 3/8", "3 of 8"),
        ("CUT-OFF SCORE 6 / 8 marks", "6 of 8"),
        ("Cut Score:\n6/8", "6 of 8"),
        ("Pass mark: 60%", "60%"),
        ("Passing score = 75 percent", "75%"),
        ("Cut Score: 6", "6 of 8"),
        ("Cut Score: 6/8 (75%)", "6 of 8"),
        ("TO PASS, STUDENT MUST SCORE >=6 (OUT OF 8 POINTS) & MEET ALL CRITICAL CRITERIA", "6 of 8"),
        ("TO PASS, STUDENT MUST SCORE ≥5 (OUT OF 8 POINTS) & MEET ALL CRITICAL CRITERIA.", "5 of 8"),
    ],
)
def test_a_different_cut_score_is_a_warning_and_changes_no_verdict(assessor, tail, printed) -> None:  # noqa: F811
    sheet = _sheet(assessor, tail)

    assert sheet.get("warnings") == [
        f"The case study prints a cut score of {printed}; this result uses 4 of 8 (at least half of the criteria)."
    ]
    assert sheet["scoring_summary"]["pass_fail"] == "Pass"


@pytest.mark.parametrize(
    "tail",
    [
        "",
        "Cut Score: 4/8",
        "Cut Score: 50%",
        "Cut Score: 4",
        "TO PASS, STUDENT MUST SCORE ≥4 (OUT OF 8 POINTS) & MEET ALL CRITICAL CRITERIA.",
        # Not this checklist's, or not certain what it says.
        "Communication cut score: 11/21",
        "Cut Score: 4/8 (Part 2: 11/21)",
        "Cut Score: 11/21",
        "Cut Score: 6/10",
        "Cut Score: 60",
        "Cut Score: ___ /8",
        "Cut Score: /8",
        "Cut Score: 5-6",
        "Cut Score: > 5",
        "Cut Score: more than 5/8",
        "Cut Score: 9/8",
        "Cut Score: 0/8",
        "Cut Score: 6/8 (60%)",
        "Cut Score: 6/8/2024",
        "Cut Score: 6/8\nPass mark: 5/8",
        "TO PASS, STUDENT MUST SCORE >=6 (OUT OF\n10 POINTS)",
        "Cut Score\n9. Another line",
        "The student explains what the score means: 6/8.",
    ],
)
def test_an_agreeing_or_unclear_cut_score_says_nothing(assessor, tail) -> None:  # noqa: F811
    assert "warnings" not in _sheet(assessor, tail)


def test_an_odd_number_of_criteria_needs_the_larger_half(assessor) -> None:  # noqa: F811
    assert "warnings" not in _sheet(assessor, "Cut Score: 4/7", count=7)
    [warning] = _sheet(assessor, "Cut Score: 3/7", count=7)["warnings"]
    assert "3 of 7" in warning and "uses 4 of 7" in warning


def test_a_panel_sheet_says_it_once(tmp_path, monkeypatch, adjudicator) -> None:  # noqa: F811
    monkeypatch.setattr(
        panel_case, "CASE_STUDY_TEXT", panel_case.CASE_STUDY_TEXT.replace("References:", "Cut Score: 3/3\nReferences:")
    )
    paths = panel_case.write_inputs(tmp_path, {
        key: panel_case.marker_sheet(["Yes", "No", "Yes"], provider=key[0], model="m") for key in ("a__m", "b__m")
    })
    router, _provider = panel_case.router_with([panel_case.FEEDBACK_REPLY])

    adjudicator["run_panel"](panel_case.args_for(adjudicator, paths, "a__m", "b__m"), router)

    final, _record = panel_case.final_and_record(paths)
    printed = [note for note in final["panel"]["warnings"] if "cut score of 3 of 3" in note]
    assert len(printed) == 1
    assert final["warnings"] == final["panel"]["warnings"]
    assert final["scoring_summary"]["pass_fail"] == "Pass"


@pytest.mark.parametrize("pdf", sorted((ROOT / "case_studies").glob("*.pdf")), ids=lambda path: path.stem)
def test_the_shipped_case_studies_agree_with_the_half_rule(assessor, pdf) -> None:  # noqa: F811
    rubric = case_study_rubric.load_case_study_rubric(pdf)
    assert "Cut Score" in rubric.rubric_section_text
    assessor.configure(rubric.criteria, [_content_reply([
        {"id": n, "label": item["label"], "value": "Yes", "timestamp": "00:00:05", "reason": "Observed."}
        for n, item in enumerate(rubric.criteria, start=1)
    ])])
    assessor.module.load_case_study_rubric = lambda *a, **k: rubric
    assert assessor.module.main() == 0
    assert "warnings" not in json.loads(assessor.output.read_text(encoding="utf-8"))
