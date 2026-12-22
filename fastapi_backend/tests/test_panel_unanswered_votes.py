"""A marker has no vote on a criterion it did not answer.

The validator writes "No" for a criterion a marker gave no usable Yes/No for.
On that marker's own sheet the placeholder may stand, with a warning. In a
panel it used to be counted as the marker's vote, so a verdict nobody gave
could decide a criterion by majority or tie-break and flip pass/fail, and the
final sheet did not say so. The sheets here come from the real validator and
go through the real adjudicator run, so the flag has to survive the file.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.llm.base import LLMConfigError
from app.llm.panel import TieBreak
from app.pipeline.marking import reconciliation as r
from tests.test_panel_adjudicator import (
    FEEDBACK_REPLY,
    adjudicator,  # noqa: F401 - the module fixture
    args_for,
    final_and_record,
    router_with,
    write_inputs,
)

LABELS = [
    "Introduces self",
    "Asks about allergies",
    "Asks about duration",
    "Explains the plan",
    "Checks understanding",
    "Washes hands",
    "Asks about medicines",
    "Thanks the patient",
]


def rubric(count: int, critical: tuple[int, ...]) -> list[dict[str, Any]]:
    return [{"label": label, "is_critical": index in critical} for index, label in enumerate(LABELS[:count])]


RUBRIC = rubric(4, (0,))


def case_study_text(criteria: list[dict[str, Any]]) -> str:
    return (
        "[Page 1]\nA patient presents to the pharmacy asking for advice about a rash. The student must take "
        "a history and explain the plan. This context is long enough to count as extractable text.\n\n"
        "[Page 2]\nAnalytical Checklist\n"
        + "\n".join(
            f"{index}. {'[CRITICAL CRITERIA] ' if item['is_critical'] else ''}{item['label']}"
            for index, item in enumerate(criteria, start=1)
        )
        + "\nReferences: none."
    )


def reply_with(values: list[str | None]) -> dict[str, Any]:
    """A marker's reply; ``None`` leaves the criterion out altogether."""
    return {
        "criteria": [
            {"id": index, "label": label, "value": value, "timestamp": "00:01:01", "reason": f"saw {value}"}
            for index, (label, value) in enumerate(zip(LABELS, values, strict=False), start=1)
            if value is not None
        ],
        "keep_start_stop": {"keep": "Keep greeting.", "start": "Start summarising.", "stop": "Stop rushing."},
        "overall_summary": "Good.",
    }


def marker(script: dict[str, Any], values: list[str | None], model: str, criteria: Any = RUBRIC) -> dict[str, Any]:
    """The sheet the assessor writes for that reply."""
    check = script["check_output"](reply_with(values), criteria)
    assert not check.fatal, check.fatal
    sheet = {**check.payload, "model": model, "model_provider": "p", "prompt_version": "content-marking-v3"}
    sheet["keep_start_stop"] = {name: f"{model} {name}" for name in ("keep", "start", "stop")}
    if check.issues:
        sheet["warnings"] = check.issues
    sheet["scoring_summary"] = script["compute_scoring_summary"](sheet["criteria"])
    return sheet


def panel_inputs(
    tmp_path: Path, script: dict[str, Any], criteria: Any = RUBRIC, **markers: list[str | None]
) -> dict[str, Path]:
    paths = write_inputs(tmp_path, {key: marker(script, values, key, criteria) for key, values in markers.items()})
    paths["case"].write_text(case_study_text(criteria), encoding="utf-8")
    return paths


def prompts_sent(provider: Any) -> list[str]:
    """The user message of every call the provider goes on to receive."""
    sent: list[str] = []
    complete = provider.complete

    def record(request: Any, model: str, mode: Any) -> Any:
        sent.append(request.messages[-1]["content"])
        return complete(request, model, mode)

    provider.complete = record
    return sent


def run(script: dict[str, Any], paths: dict[str, Path], *keys: str, router: Any = None, **extra: Any):
    assert script["run_panel"](args_for(script, paths, *keys, **extra), router) == 0
    return final_and_record(paths)


# --- the flag ---------------------------------------------------------------


def test_a_placeholder_is_flagged_and_a_genuine_no_is_not(adjudicator) -> None:  # noqa: F811
    reply = reply_with(["Yes", "Yes", "Partial", "No"])
    reply["criteria"][3]["reason"] = ""  # a real No with no reason gets the placeholder reason text

    criteria = adjudicator["check_output"](reply, RUBRIC).payload["criteria"]

    assert [item.get("placeholder") for item in criteria] == [None, None, True, None]
    clean = adjudicator["check_output"](reply_with(["Yes", "No", "Yes", "No"]), RUBRIC).payload["criteria"]
    assert not any("placeholder" in item for item in clean)


def test_a_model_cannot_flag_its_own_answer(adjudicator) -> None:  # noqa: F811
    """A guard: it also passed before the flag existed."""
    reply = reply_with(["Yes", "No", "Yes", "Yes"])
    reply["criteria"][1]["placeholder"] = True
    criteria = adjudicator["check_output"](reply, RUBRIC).payload["criteria"]
    assert not any("placeholder" in item for item in criteria)


def test_the_flag_survives_the_adjudicators_validation_and_a_sheet_without_it_still_loads(
    tmp_path: Path, adjudicator  # noqa: F811
) -> None:
    sheet = marker(adjudicator, ["Yes", "Yes", "No", None], "a")
    path = tmp_path / "a.json"
    path.write_text(json.dumps(sheet), encoding="utf-8")
    loaded, _payload = adjudicator["load_marker_sheet"](path, RUBRIC)
    assert [vote.value for vote in loaded.criteria] == ["Yes", "Yes", "No", r.NO_ANSWER]

    for item in sheet["criteria"]:
        item.pop("placeholder", None)
    path.write_text(json.dumps(sheet), encoding="utf-8")
    before, _payload = adjudicator["load_marker_sheet"](path, RUBRIC)
    assert [vote.value for vote in before.criteria] == ["Yes", "Yes", "No", "No"]


def test_a_critical_placeholder_is_still_refused(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    assert adjudicator["check_output"](reply_with(["Partial", "Yes", "Yes", "Yes"]), RUBRIC).fatal
    sheet = marker(adjudicator, ["No", "Yes", "Yes", "Yes"], "a")
    sheet["criteria"][0]["placeholder"] = True
    path = tmp_path / "a.json"
    path.write_text(json.dumps(sheet), encoding="utf-8")
    with pytest.raises(ValueError, match="Critical criterion 1"):
        adjudicator["load_marker_sheet"](path, RUBRIC)


# --- what it decides --------------------------------------------------------


@pytest.mark.parametrize("policy", ["strict", "lenient", "first_marker"])
def test_the_one_marker_that_answered_decides(tmp_path: Path, adjudicator, policy: str) -> None:  # noqa: F811
    paths = panel_inputs(tmp_path, adjudicator, a=["Yes", "Yes", "No", "Partial"], b=["Yes", "Yes", "No", "Yes"])

    final, record = run(adjudicator, paths, "a", "b", tie_break=policy)

    assert final["criteria"][3]["value"] == "Yes"
    assert "placeholder" not in final["criteria"][3]
    assert final["criteria"][3]["reason"] == "saw Yes"
    assert record["disputes"] == []
    entry = final["panel"]["criteria"][3]
    assert entry["votes"] == [r.NO_ANSWER, "Yes"]
    assert entry["resolution"] == r.RESOLUTION_SOLE_MARKER
    [warning] = [text for text in final["warnings"] if "Criterion 4" in text]
    assert "'Explains the plan'" in warning and "a" in warning
    assert warning in final["panel"]["warnings"]


def test_a_placeholder_cannot_flip_the_verdict_by_the_strict_policy(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    paths = panel_inputs(tmp_path, adjudicator, a=["Yes", "Yes", "No", "Partial"], b=["Yes", "No", "No", "Yes"])
    final, _record = run(adjudicator, paths, "a", "b", tie_break="strict")
    assert [item["value"] for item in final["criteria"]] == ["Yes", "No", "No", "Yes"]
    assert final["scoring_summary"]["pass_fail"] == "Pass"


def test_a_placeholder_is_no_part_of_a_majority(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    # Criterion 4: a gave no verdict, b No, c Yes. One against one, so the policy
    # decides; the placeholder used to make it two against one.
    paths = panel_inputs(
        tmp_path,
        adjudicator,
        a=["Yes", "Yes", "No", "Partial"],
        b=["Yes", "No", "No", "No"],
        c=["Yes", "No", "No", "Yes"],
    )
    final, _record = run(adjudicator, paths, "a", "b", "c")
    assert final["criteria"][3]["value"] == "Yes"
    assert final["panel"]["criteria"][3]["resolution"] == "tie_break:lenient"
    assert final["panel"]["criteria"][3]["sided_with"] == 2


def test_first_marker_means_the_first_marker_that_answered(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    paths = panel_inputs(
        tmp_path,
        adjudicator,
        a=["Yes", "Yes", "Yes", None],
        b=["Yes", "Yes", "Yes", "Yes"],
        c=["Yes", "Yes", "Yes", "No"],
    )
    final, _record = run(adjudicator, paths, "a", "b", "c", tie_break="first_marker")
    assert final["criteria"][3]["value"] == "Yes"
    assert final["panel"]["criteria"][3]["sided_with"] == 1


def test_two_markers_that_agree_settle_it_whatever_the_third_left_out(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    paths = panel_inputs(
        tmp_path,
        adjudicator,
        a=["Yes", "Yes", "Yes", None],
        b=["Yes", "Yes", "Yes", "Yes"],
        c=["Yes", "Yes", "Yes", "Yes"],
    )
    final, record = run(adjudicator, paths, "a", "b", "c", tie_break="strict")
    assert record["disputes"] == []
    assert final["criteria"][3]["value"] == "Yes"
    assert final["panel"]["criteria"][3]["resolution"] == r.RESOLUTION_AGREED


# --- nobody answered --------------------------------------------------------


def test_a_criterion_no_marker_answered_is_a_labelled_placeholder(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    paths = panel_inputs(tmp_path, adjudicator, a=["Yes", "Yes", "Yes", None], b=["Yes", "Yes", "Yes", "Partial"])
    router, provider = router_with([FEEDBACK_REPLY])
    prompts = prompts_sent(provider)

    final, record = run(adjudicator, paths, "a", "b", router=router)

    assert record["disputes"] == []
    assert final["criteria"][3]["value"] == "No"
    assert final["criteria"][3]["placeholder"] is True
    assert final["scoring_summary"]["pass_fail"] == "Pass"
    entry = final["panel"]["criteria"][3]
    assert entry["votes"] == [r.NO_ANSWER, r.NO_ANSWER]
    assert entry["resolution"] == r.RESOLUTION_UNANSWERED
    assert any("Criterion 4" in text and "no marker" in text for text in final["warnings"])
    # The feedback is written from verdicts, and this is not one.
    [prompt] = prompts
    assert "Asks about duration: Yes" in prompt
    assert "Explains the plan: No" not in prompt


def deciding_blank(tmp_path: Path, script: dict[str, Any]) -> dict[str, Path]:
    """Each marker passes with or without criterion 4, which neither answered.

    Deny both disputes and only that blank stands between the student and a
    pass: 1 Yes of 4 as written, 2 of 4 had it been answered Yes.
    """
    return panel_inputs(tmp_path, script, a=["Yes", "Yes", "No", None], b=["Yes", "No", "Yes", None])


def test_a_blank_that_would_decide_the_verdict_degrades_to_one_markers_own_sheet(
    tmp_path: Path, adjudicator  # noqa: F811
) -> None:
    """Single mode passes with either marker, so the panel may not fail the run."""
    paths = deciding_blank(tmp_path, adjudicator)
    own = json.loads(paths["a"].read_text(encoding="utf-8"))

    final, record = run(adjudicator, paths, "a", "b", tie_break="strict", warning=["Marker c failed and was left out"])

    assert final["criteria"] == own["criteria"]
    assert final["scoring_summary"] == own["scoring_summary"]
    assert final["scoring_summary"]["pass_fail"] == "Pass"
    assert final["keep_start_stop"] == own["keep_start_stop"]
    assert final["model"] == "panel(p:a)"
    degraded = final["panel"]["degraded"]
    assert (degraded["effective_mode"], degraded["marker"]) == ("single", "a")
    assert "criterion 4 ('Explains the plan')" in degraded["reason"]
    assert "It agrees with the panel on every critical criterion" in degraded["reason"]
    assert "Marker c failed and was left out" in final["panel"]["warnings"]
    assert any(text.startswith("No adjudicator was available") for text in final["panel"]["warnings"])
    assert any("Criterion 4" in text for text in final["panel"]["warnings"])
    assert paths["a"].exists() and paths["b"].exists(), "the marker sheets are evidence, and stay"
    assert [item["value"] for item in record["resolutions"]] == ["No", "No"], "the record is this run's"


def degraded_run(
    tmp_path: Path, script: dict[str, Any], order: tuple[str, ...], criteria: Any, settled: str, **markers: Any
) -> dict[str, Any]:
    """The degraded sheet when the adjudicator answers ``settled`` (Y/N per criterion, all disputed)."""
    paths = panel_inputs(tmp_path, script, criteria, **markers)
    reply = {
        "resolutions": [
            resolution(index, "Yes" if letter == "Y" else "No") for index, letter in enumerate(settled, start=1)
        ]
    }
    router, _provider = router_with([json.dumps(reply)])

    final, record = run(script, paths, *order, router=router)

    shown = final["panel"]["degraded"]["marker"]
    assert shown in final["panel"]["degraded"]["reason"]
    # The sheet, its feedback and the record all speak for one marker.
    assert final["keep_start_stop"]["keep"] == f"{shown} keep"
    assert record["feedback"]["source"] == f"marker:{shown}"
    return final


def test_a_degraded_sheet_names_the_adjudicator_that_answered(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    final = degraded_run(
        tmp_path, adjudicator, ("a", "b"), RUBRIC, "YNN", a=["Yes", "Yes", "Yes", None], b=["No", "No", "No", None]
    )
    named = final["panel"]["adjudicator"]
    assert (named["called"], named["provider_id"], named["model"]) == (True, "deepseek", "deepseek-chat")
    assert not any("adjudicator" in text for text in final["panel"]["warnings"]), "it settled everything"


def test_a_degraded_sheet_says_the_adjudicator_was_down(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    paths = deciding_blank(tmp_path, adjudicator)
    router, _provider = router_with([LLMConfigError("adjudicator is down")])

    final, _record = run(adjudicator, paths, "a", "b", tie_break="strict", router=router)

    assert final["panel"]["degraded"]
    assert final["panel"]["adjudicator"]["called"] is True
    assert final["panel"]["adjudicator"]["model"] == "", "nobody answered, so nobody is named"
    [note] = [text for text in final["panel"]["warnings"] if "The adjudicator did not settle" in text]
    assert "adjudicator is down" in note


# Two markers fail the student and one passes; the majority settles every
# criterion but 4, which nobody answered, and c is the one whose sheet stands.
OUTVOTED = {
    "a": ["No", "Yes", "No", None, "No", "No", "Yes", "No"],
    "b": ["Yes", "No", "Yes", None, "Yes", "Yes", "No", "No"],
    "c": ["Yes", "Yes", "No", None, "No", "No", "Yes", "Yes"],
}


def test_a_one_marker_sheet_says_what_it_contradicts(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    paths = panel_inputs(tmp_path, adjudicator, rubric(8, (0, 1)), **OUTVOTED)
    dead = "Marker d failed and was left out"

    final, _record = run(adjudicator, paths, "a", "b", "c", warning=[dead])

    assert final["panel"]["degraded"]["marker"] == "c"
    assert final["scoring_summary"]["pass_fail"] == "Pass"
    notes = final["panel"]["warnings"]
    assert notes[:2] == [
        "The other markers' own results: a Fail, b Fail.",
        "This sheet says Yes where the panel decided No: criterion 8 ('Thanks the patient').",
    ]
    assert dead in notes
    # A later run rebuilds the sheet over the same marker files: same notes, once each.
    again, _record = run(adjudicator, paths, "a", "b", "c", warning=[dead])
    assert again["panel"]["warnings"] == notes
    assert len(set(notes)) == len(notes)


def test_the_contradictions_are_listed_both_ways_and_stay_short() -> None:
    label = "Explores the patient's ideas, concerns and expectations about the condition and its treatment"
    count = 24
    shown = r.MarkerSheet(
        key="a",
        provider_id="p",
        model="a",
        criteria=tuple(r.MarkerVote(value) for value in ["Yes", "No", r.NO_ANSWER, r.NO_ANSWER] * (count // 4)),
    )
    other = r.MarkerSheet(key="b", provider_id="p", model="b", criteria=(), scoring_summary={"pass_fail": "Pass"})
    # The last of each four nobody answered: the panel decided nothing there.
    final = [
        {"label": label, "value": value, **({"placeholder": True} if index % 4 == 3 else {})}
        for index, value in enumerate(["No", "Yes", "Yes", "No"] * (count // 4))
    ]

    results, yes_for_no, no_for_yes = r.one_marker_sheet_notes(shown, [shown, other], final)

    assert results == "The other marker's own result: b Pass."
    assert yes_for_no.startswith("This sheet says Yes where the panel decided No: criteria 1 (")
    assert [f" {number} (" in yes_for_no for number in (1, 5, 21, 2, 3, 4)] == [True] * 3 + [False] * 3
    # A criterion only this marker left blank reads No on the sheet.
    assert no_for_yes.startswith("This sheet says No where the panel decided Yes: criteria 2 (")
    assert [f" {number} (" in no_for_yes for number in (2, 3, 23, 1, 4)] == [True] * 3 + [False] * 2
    assert len(no_for_yes) < 12 * 60


@pytest.mark.parametrize("called", [False, True])
def test_a_one_marker_sheet_does_not_say_its_marks_were_settled_by_the_panel(
    tmp_path: Path, adjudicator, called: bool  # noqa: F811
) -> None:
    paths = panel_inputs(tmp_path, adjudicator, rubric(8, (0, 1)), **OUTVOTED)
    # Usable for criterion 1 only, at the first try and at both repairs.
    reply = {"resolutions": [resolution(index, "Yes" if index == 1 else "Unsure") for index in (1, 2, 3, 5, 6, 7, 8)]}
    router = router_with([json.dumps(reply)] * 3)[0] if called else None

    final, record = run(adjudicator, paths, "a", "b", "c", router=router)

    assert {item["resolution"] for item in record["resolutions"]} == {"majority"} | ({"adjudicated"} if called else set())
    [note] = [text for text in final["panel"]["warnings"] if "tie-break" in text]
    assert " went to " not in note
    assert "the panel's verdicts on " in note


def test_random_panels_keep_their_marks_verdict_and_choice_of_sheet(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    """A guard: 60 random panels and the result recorded for each."""
    cases = json.loads((Path(__file__).parent / "data" / "panel_verdicts_golden.json").read_text(encoding="utf-8"))
    shown = 0
    for number, case in enumerate(cases):
        folder = tmp_path / str(number)
        folder.mkdir()
        assert golden_result(folder, adjudicator, case) == case["result"], case
        shown += case["result"]["marker"] is not None
    assert len(cases) == 60 and shown == 40


def golden_result(folder: Path, script: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    """Y / N / - per criterion, for each marker, the adjudicator and the final sheet."""
    words = {"Y": "Yes", "N": "No", "-": None}
    markers = {key: [words[letter] for letter in votes] for key, votes in case["markers"].items()}
    criteria = rubric(len(case["markers"]["a"]), tuple(case["critical"]))
    paths = panel_inputs(folder, script, criteria, **markers)
    router = None
    if case["adjudicator"]:
        disputed = [
            index for index, votes in enumerate(zip(*markers.values(), strict=True), start=1) if len({*votes} - {None}) > 1
        ]
        reply = {"resolutions": [resolution(index, words[case["adjudicator"][index - 1]]) for index in disputed]}
        router, _provider = router_with([json.dumps(reply)] * bool(disputed) + [FEEDBACK_REPLY])
    final, _record = run(script, paths, *markers, router=router, tie_break=case["tie_break"])
    return {
        "criteria": "".join("-" if item.get("placeholder") else item["value"][0] for item in final["criteria"]),
        "pass_fail": final["scoring_summary"]["pass_fail"],
        "marker": (final["panel"]["degraded"] or {}).get("marker"),
        "how": [item["resolution"] for item in final["panel"]["criteria"]],
    }


def test_a_degraded_sheet_claims_nothing_about_critical_criteria_the_rubric_lacks(
    tmp_path: Path, adjudicator  # noqa: F811
) -> None:
    criteria = rubric(4, ())
    paths = panel_inputs(tmp_path, adjudicator, criteria, a=["Yes", "Yes", "No", None], b=["Yes", "No", "Yes", None])

    final, _record = run(adjudicator, paths, "a", "b", tie_break="strict")

    assert "critical" not in final["panel"]["degraded"]["reason"]


def test_a_criterion_only_the_shown_marker_left_blank_is_not_said_of_every_marker(
    tmp_path: Path, adjudicator  # noqa: F811
) -> None:
    """b answered criterion 4; a, whose sheet is shown, did not."""
    final = degraded_run(
        tmp_path, adjudicator, ("a", "b"), rubric(5, (0,)), "YYN", a=["Yes"] * 3 + [None] * 2, b=["No"] * 4 + [None]
    )

    assert final["panel"]["degraded"]["marker"] == "a"
    [note] = [text for text in final["panel"]["warnings"] if "Criterion 4" in text]
    assert "marker a gave no usable Yes/No" in note
    assert "no marker" not in note
    assert "criterion 4" not in final["panel"]["degraded"]["reason"]
    assert "criterion 5" in final["panel"]["degraded"]["reason"]


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_the_degraded_sheet_is_not_one_the_panel_overruled_on_a_critical_criterion(
    tmp_path: Path, adjudicator, order: tuple[str, str]  # noqa: F811
) -> None:
    """b matches two of the three verdicts and a only one, but b's critical No
    was overruled and would fail the student by itself."""
    final = degraded_run(
        tmp_path, adjudicator, order, RUBRIC, "YNN", a=["Yes", "Yes", "Yes", None], b=["No", "No", "No", None]
    )
    assert final["panel"]["degraded"]["marker"] == "a"
    assert final["scoring_summary"]["pass_fail"] == "Pass"


@pytest.mark.parametrize("order", [("a", "b", "c"), ("a", "c", "b"), ("b", "a", "c"), ("c", "b", "a")])
def test_of_three_markers_the_closest_of_those_right_on_the_critical_criteria_is_shown(
    tmp_path: Path, adjudicator, order: tuple[str, ...]  # noqa: F811
) -> None:
    """a is as close as c, but wrong on the critical criterion; b is right on it, but further off."""
    final = degraded_run(
        tmp_path,
        adjudicator,
        order,
        RUBRIC,
        "YNN",
        a=["No", "No", "No", None],
        b=["Yes", "Yes", "Yes", None],
        c=["Yes", "No", "Yes", None],
    )
    assert final["panel"]["degraded"]["marker"] == "c"


@pytest.mark.parametrize("order", [("a", "b", "c"), ("c", "b", "a")])
def test_the_shown_sheet_is_the_closest_by_the_marks_it_shows(
    tmp_path: Path, adjudicator, order: tuple[str, ...]  # noqa: F811
) -> None:
    """c left two criteria blank that the panel decided No, and its sheet says No
    there: one mark apart from the panel, where a and b are two apart."""
    paths = panel_inputs(
        tmp_path,
        adjudicator,
        rubric(7, ()),
        a=["No", None, "Yes", "No", None, "No", "No"],
        b=["Yes", None, "No", "No", "No", None, "No"],
        c=["Yes", None, "Yes", "Yes", None, "Yes", None],
    )

    final, _record = run(adjudicator, paths, *order)

    assert final["panel"]["degraded"]["marker"] == "c"
    assert final["scoring_summary"]["pass_fail"] == "Pass"
    differs = [text for text in final["panel"]["warnings"] if text.startswith("This sheet says")]
    assert differs == ["This sheet says Yes where the panel decided No: criterion 4 ('Explains the plan')."]


def test_a_majority_is_counted_of_the_markers_that_answered(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    paths = panel_inputs(
        tmp_path,
        adjudicator,
        a=["Yes", "Yes", "Yes", "Yes"],
        b=["Yes", "Yes", "Yes", "Yes"],
        c=["Yes", "Yes", "Yes", "No"],
        d=["Yes", "Yes", "Yes", None],
    )

    final, _record = run(adjudicator, paths, "a", "b", "c", "d")

    assert "(2 of the 3 markers that answered)" in final["criteria"][3]["reason"]


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_markers_right_on_different_critical_criteria_are_compared_by_closeness(
    tmp_path: Path, adjudicator, order: tuple[str, str]  # noqa: F811
) -> None:
    final = degraded_run(
        tmp_path,
        adjudicator,
        order,
        rubric(5, (0, 1)),
        "YYNN",
        a=["Yes", "No", "No", "No", None],
        b=["No", "Yes", "Yes", "Yes", None],
    )
    assert final["panel"]["degraded"]["marker"] == "a"
    assert "No marker's sheet agrees with the panel on every critical criterion" in final["panel"]["degraded"]["reason"]


@pytest.mark.parametrize("order", [("a", "b", "c"), ("c", "b", "a")])
def test_when_no_sheet_is_right_on_every_critical_criterion_all_are_compared(
    tmp_path: Path, adjudicator, order: tuple[str, ...]  # noqa: F811
) -> None:
    final = degraded_run(
        tmp_path,
        adjudicator,
        order,
        rubric(5, (0, 1)),
        "YYNN",
        a=["Yes", "No", "Yes", "Yes", None],
        b=["No", "Yes", "Yes", "Yes", None],
        c=["No", "No", "No", "No", None],
    )
    assert final["panel"]["degraded"]["marker"] == "c"
    assert "No marker's sheet agrees with the panel on every critical criterion" in final["panel"]["degraded"]["reason"]


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_panel_order_only_breaks_a_tie_between_equally_close_sheets(
    tmp_path: Path, adjudicator, order: tuple[str, str]  # noqa: F811
) -> None:
    """A guard: the first marker was also the choice before closeness was."""
    paths = deciding_blank(tmp_path, adjudicator)  # each matches two of Yes, No, No
    final, _record = run(adjudicator, paths, *order, tie_break="strict")
    assert final["panel"]["degraded"]["marker"] == order[0]


def test_a_degraded_sheet_written_again_pays_for_nothing(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    """A degraded sheet is refreshed whenever the step runs again, a job retry
    after another branch failed included. Same sheets, same answer, no call."""
    paths = deciding_blank(tmp_path, adjudicator)
    denied = json.dumps({"resolutions": [resolution(2, "No"), resolution(3, "No")]})
    router, provider = router_with([denied])
    first, _record = run(adjudicator, paths, "a", "b", router=router)
    assert first["panel"]["degraded"]
    assert len(provider.calls) == 1, "no feedback is merged for a sheet that is one marker's own"

    router, provider = router_with([])
    again, record = run(adjudicator, paths, "a", "b", router=router)

    assert provider.calls == []
    assert again == first
    assert record["adjudication"]["ok"] is True


# --- what is said about it --------------------------------------------------


def test_agreement_and_kappa_count_only_criteria_two_markers_answered() -> None:
    def sheet(key: str, values: list[str]) -> r.MarkerSheet:
        return r.MarkerSheet.from_payload(
            key,
            {"criteria": [{"value": "No", "placeholder": True} if value == "-" else {"value": value} for value in values]},
        )

    sheets = [sheet("a", ["Yes", "Yes", "No", "-"]), sheet("b", ["Yes", "No", "No", "No"])]
    summary = r.agreement_summary(r.reconcile(r.align_sheets(sheets, RUBRIC)), sheets)
    assert (summary["total"], summary["agreed"], summary["disputed"]) == (3, 2, 1)
    assert summary["percent"] == 0.6667
    assert summary["cohen_kappa"] == r.cohen_kappa(["Yes", "Yes", "No"], ["Yes", "No", "No"])

    nothing = [sheet("a", ["-"] * 4), sheet("b", ["Yes"] * 4)]
    summary = r.agreement_summary(r.reconcile(r.align_sheets(nothing, RUBRIC)), nothing)
    assert (summary["total"], summary["percent"], summary["cohen_kappa"]) == (0, None, None)


def test_a_placeholder_does_not_make_a_markers_feedback_look_closest() -> None:
    a = r.MarkerSheet(key="a", provider_id="p", model="a", criteria=(r.MarkerVote("Yes"), r.MarkerVote(r.NO_ANSWER)))
    b = r.MarkerSheet(key="b", provider_id="p", model="b", criteria=(r.MarkerVote("Yes"), r.MarkerVote("No")))
    assert r.closest_sheet_index(["Yes", "No"], [a, b]) == 1


def test_an_unflagged_unknown_value_is_still_refused() -> None:
    """A guard: it also passed before the flag existed."""
    sheets = [
        r.MarkerSheet.from_payload(key, {"criteria": [{"value": value}]})
        for key, value in (("a", "Yes"), ("b", ""))
    ]
    with pytest.raises(r.SheetAlignmentError, match="other than Yes/No"):
        r.align_sheets(sheets, RUBRIC[:1])


def test_the_adjudicator_is_shown_only_the_markers_that_answered(tmp_path: Path, adjudicator) -> None:  # noqa: F811
    paths = panel_inputs(
        tmp_path,
        adjudicator,
        a=["Yes", "Yes", "Yes", "Partial"],
        b=["Yes", "Yes", "Yes", "Yes"],
        c=["Yes", "Yes", "Yes", "No"],
    )
    order = [position for position in r.shuffled_order("s1:3", 3) if position != 0]
    letter = "AB"[order.index(2)]
    router, provider = router_with([adjudicated(4, "No", letter), FEEDBACK_REPLY])
    prompts = prompts_sent(provider)

    final, record = run(adjudicator, paths, "a", "b", "c", router=router)

    [dispute] = record["disputes"]
    assert sorted(position["marker_key"] for position in dispute["positions"]) == ["b", "c"]
    assert "saw Yes" in prompts[0] and "saw No" in prompts[0]
    assert "saw Partial" not in prompts[0] and r.NO_ANSWER not in prompts[0]
    assert final["panel"]["criteria"][3]["sided_with"] == 2, "the letter maps back past the marker left out"


def test_a_lone_survivors_placeholder_is_labelled_on_the_degraded_sheet(adjudicator) -> None:  # noqa: F811
    payload = marker(adjudicator, ["Yes", "Yes", "Yes", None], "a")
    final = r.degraded_panel_sheet(
        payload,
        r.MarkerSheet.from_payload("a", payload),
        reason="b died",
        tie_break=TieBreak.LENIENT,
        warnings=["Marker b failed"],
    )
    assert final["criteria"] == payload["criteria"]
    assert [item["resolution"] for item in final["panel"]["criteria"]] == [r.RESOLUTION_SOLE_MARKER] * 3 + [
        r.RESOLUTION_UNANSWERED
    ]
    assert final["panel"]["criteria"][3]["votes"] == [r.NO_ANSWER]
    assert final["panel"]["warnings"][0] == "Marker b failed"
    assert any("Criterion 4" in text and "marker a gave no usable" in text for text in final["panel"]["warnings"])


# --- the adjudicator's reply ------------------------------------------------


def resolution(index: int, value: str, sided_with: str = "neither", timestamp: str = "00:01:01") -> dict[str, Any]:
    return {"index": index, "value": value, "timestamp": timestamp, "reason": "judged", "sided_with": sided_with}


def adjudicated(index: int, value: str, sided_with: str) -> str:
    return json.dumps({"resolutions": [resolution(index, value, sided_with)]})


PROSE = "I am sorry, I cannot return corrected JSON; the verdicts stand as given."


def test_siding_with_an_examiner_who_said_the_opposite_names_nobody_and_costs_nothing(
    tmp_path: Path, adjudicator  # noqa: F811
) -> None:
    """The letter is provenance: it changes no mark, so it buys no repair."""
    paths = panel_inputs(tmp_path, adjudicator, a=["Yes", "Yes", "Yes", "Yes"], b=["Yes", "Yes", "Yes", "No"])
    said_yes = "AB"[r.shuffled_order("s1:3", 2).index(0)]
    router, provider = router_with([adjudicated(4, "No", said_yes), FEEDBACK_REPLY])

    final, record = run(adjudicator, paths, "a", "b", router=router)

    assert final["criteria"][3]["value"] == "No"
    assert final["panel"]["criteria"][3]["resolution"] == "adjudicated"
    assert final["panel"]["criteria"][3]["sided_with"] is None
    assert final["panel"]["adjudicator"]["ok"] is True
    assert record["adjudication"]["repair_attempts"] == 0
    assert len(provider.calls) == 2


def test_only_a_letter_of_this_dispute_that_marked_the_verdict_is_kept(adjudicator) -> None:  # noqa: F811
    disputes = [
        {"index": 1, "positions": [{"letter": "A", "value": "Yes"}, {"letter": "B", "value": "No"}]},
        {"index": 2, "positions": [{"letter": letter, "value": "Yes"} for letter in "ABC"]},
    ]

    def sided(index: int, letter: Any) -> Any:
        payload = {"resolutions": [resolution(1, "Yes"), resolution(2, "Yes")]}
        payload["resolutions"][index - 1]["sided_with"] = letter
        resolutions, issues = adjudicator["validate_adjudication_output"](payload, disputes)
        assert issues == []
        return resolutions[index]["sided_with"]

    assert sided(1, "a") == "A"
    assert sided(2, "C") == "C"
    for letter in ("B", "C", "Z", "neither", "", None):
        assert sided(1, letter) is None, letter


@pytest.mark.parametrize(("policy", "verdict"), [("lenient", "No"), ("strict", "Yes")])
def test_a_repair_never_loses_a_verdict_already_given(
    tmp_path: Path, adjudicator, policy: str, verdict: str  # noqa: F811
) -> None:
    """Every verdict usable, one timestamp past the end, and the repairs answer
    in prose: the verdicts used to go, and the tie-break marked the student."""
    paths = panel_inputs(tmp_path, adjudicator, a=["Yes", "Yes", "Yes", "Yes"], b=["Yes", "Yes", "No", "No"])
    first = json.dumps({"resolutions": [resolution(3, verdict), resolution(4, verdict, timestamp="05:00:00")]})
    router, _provider = router_with([first, PROSE, PROSE, FEEDBACK_REPLY])

    final, record = run(adjudicator, paths, "a", "b", router=router, tie_break=policy)

    assert [item["value"] for item in final["criteria"][2:]] == [verdict, verdict]
    assert [item["resolution"] for item in final["panel"]["criteria"][2:]] == ["adjudicated"] * 2
    assert final["criteria"][3]["timestamp"] == "00:00:00"
    assert final["panel"]["adjudicator"]["ok"] is True
    # The record holds the reply the verdicts came from, not only the last one.
    assert record["adjudication"]["raw_content"] == PROSE
    assert record["adjudication"]["earlier_raw_content"] == [first, PROSE]


def test_a_repair_that_answers_only_part_keeps_the_rest_and_corrects_its_own(adjudicator) -> None:  # noqa: F811
    disputes = [
        {"index": index, "label": "x", "positions": [{"letter": "A", "value": "Yes"}, {"letter": "B", "value": "No"}]}
        for index in (1, 2)
    ]
    # The router retries a short array itself, so the partial repair repeats an index.
    first = json.dumps({"resolutions": [resolution(1, "No"), resolution(2, "maybe")]})
    partial = json.dumps({"resolutions": [resolution(2, "Yes"), resolution(9, "Yes")]})
    router, _provider = router_with([first, partial, partial])

    result, _issues, _outcome = adjudicator["_completion_with_repairs"](
        router,
        [{"role": "user", "content": "x"}],
        label="t",
        expected_items=2,
        criteria_validator=adjudicator["enforce_expected_resolutions_array"],
        min_content_chars=1,
        validate=lambda payload: adjudicator["validate_adjudication_output"](payload, disputes),
        checkpoint_path=None,
        checkpoint_context={},
        checkpoint_key="k",
        checkpoint_state={},
    )

    assert {index: item["value"] for index, item in result.items()} == {1: "No", 2: "Yes"}


@pytest.mark.parametrize("replies_before_the_crash", [1, 2, 3])
def test_a_resumed_run_keeps_the_verdicts_too(
    tmp_path: Path, adjudicator, monkeypatch, replies_before_the_crash: int  # noqa: F811
) -> None:
    """Whichever reply the crash followed: the first, or a repair in prose."""
    paths = panel_inputs(tmp_path, adjudicator, a=["Yes", "Yes", "Yes", "Yes"], b=["Yes", "Yes", "Yes", "No"])
    first = json.dumps({"resolutions": [resolution(4, "No", timestamp="05:00:00")]})
    script = [first, PROSE, PROSE]
    module = adjudicator["run_panel"].__globals__
    real_write, writes = module["write_checkpoint"], []

    def crash_after(*args: Any, **kwargs: Any) -> None:
        real_write(*args, **kwargs)
        writes.append(1)
        if len(writes) == replies_before_the_crash:
            raise KeyboardInterrupt

    monkeypatch.setitem(module, "write_checkpoint", crash_after)
    router, _provider = router_with(script[:replies_before_the_crash])
    with pytest.raises(KeyboardInterrupt):
        adjudicator["run_panel"](args_for(adjudicator, paths, "a", "b"), router)
    monkeypatch.setitem(module, "write_checkpoint", real_write)

    router, provider = router_with([*script[replies_before_the_crash:], FEEDBACK_REPLY])
    final, record = run(adjudicator, paths, "a", "b", router=router)

    assert final["criteria"][3]["value"] == "No"
    assert final["panel"]["criteria"][3]["resolution"] == "adjudicated"
    assert record["adjudication"]["repair_attempts"] == 2
    assert len(provider.calls) == 4 - replies_before_the_crash
