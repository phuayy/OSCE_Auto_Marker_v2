"""The Excel mark sheet: ``GET /api/analytics/export?format=xlsx``.

``data/mark_sheet_reference.json`` holds the raw answers and scores of the 48
students on the examiners' own sheet, with no names, ids, comments or criterion
wording. The workbook is recalculated here by ``formulas``, which ignores the
stored values, so these tests check the formulas Excel would run.
"""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import formulas
import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from app.api.routes import analytics
from app.core.exceptions import AppError
from app.database.models import AssessmentResultRecord, AssessmentSessionRecord, SessionRecord
from app.database.orm import OrmDatabase
from app.domain.mark_sheet import (
    MarkSheet,
    ScoredStudentInfo,
    Verdict,
    build_mark_sheet,
    grade,
    student_numbers,
    tab_names,
    topic_of,
)
from app.domain.results_export import CriterionExportRow, ResultsExportFilter
from app.services import assessment_service
from app.services.mark_sheet_workbook import render_workbook
from tests.test_results_export import add_recording, add_result, crit, make_service
from tests.test_routes import build_test_client

REFERENCE = json.loads((Path(__file__).parent / "data" / "mark_sheet_reference.json").read_text(encoding="utf-8"))
LEVELS = {"A": "All", "M": "Most", "S": "Some", "N": "None"}
DEFAULT_SCALE = {"All": 3, "Most": 2, "Some": 1, "None": 0}


# -------------------------------------------------------------------- building


class Exam:
    """Scored sessions, as the repository hands them over."""

    def __init__(self) -> None:
        self.rows: list[CriterionExportRow] = []
        self.infos: dict[str, ScoredStudentInfo] = {}
        self.clips: dict[str, list[Any]] = {}

    def add(
        self,
        session_id: str,
        *,
        recording: str | None = None,
        name: str = "",
        content: str = "",
        critical: tuple[int, ...] = (),
        communication: str = "",
        labels: str = "Analytical",
        topic: str = "Cough",
        **info: Any,
    ) -> Exam:
        """``content`` is one of ``Y``/``N``/``?`` per criterion and
        ``communication`` one of ``A``/``M``/``S``/``N``/``?``."""
        root = recording or session_id
        self.infos[session_id] = ScoredStudentInfo(
            session_id=session_id, root_session_id=root, is_clip=recording is not None, clip_id=f"clip-{session_id}",
            case_study_file_name=f"2026-Case-1-{topic}.pdf" if topic else None, **info,
        )
        for result_type, answers in (("communication", communication), ("content", content)):
            for index, answer in enumerate(answers, start=1):
                is_content = result_type == "content"
                self.rows.append(
                    CriterionExportRow(
                        result_id=f"{session_id}-{result_type}", root_session_id=root, root_session_name=name or root,
                        root_session_created_at=None, session_id=session_id, student_name="Never Shown",
                        result_type=result_type, result_total=None, result_max=None, result_pass_fail=None,
                        criterion_index=index, criterion_label=f"{labels if is_content else 'Communication'} {index}",
                        score=None, max_score=None,
                        passed={"Y": True, "N": False}.get(answer) if is_content else None,
                        is_critical=is_content and index in critical,
                        score_label=None if is_content else LEVELS.get(answer), timestamp=None,
                    )
                )
        return self

    def sheet(self) -> MarkSheet:
        return build_mark_sheet(self.rows, self.infos, self.clips)

    def workbook(self) -> Workbook:
        return load_workbook(io.BytesIO(render_workbook(self.sheet())))


def reference_exam() -> Exam:
    exam = Exam()
    for number, session in enumerate(REFERENCE["sessions"], start=1):
        recording = f"rec{number}"
        exam.clips[recording] = [
            {"id": f"clip-{recording}-{index}", "kind": "session"} for index in range(1, len(session["students"]) + 1)
        ]
        for index, student in enumerate(session["students"], start=1):
            exam.add(
                f"{recording}-{index}", recording=recording, name=f"Session {number}", content=student["analytical"],
                critical=tuple(i for i, is_critical in enumerate(session["critical"], start=1) if is_critical),
                communication=student["communication"], scoring_scale=DEFAULT_SCALE, pass_threshold=11,
            )
    return exam


# --------------------------------------------------------------------- reading


def row_of(sheet: Worksheet, label: str) -> int:
    """The row whose column A starts with ``label``."""
    return next(row for row in range(1, sheet.max_row + 1) if str(sheet.cell(row, 1).value or "").startswith(label))


def recalculate(workbook: Workbook, tmp_path: Path) -> dict[str, dict[str, Any]]:
    """Every formula cell's freshly computed value, by sheet name and address."""
    path = tmp_path / "recalculated.xlsx"
    workbook.save(path)  # openpyxl drops the stored values
    solution = formulas.ExcelModel().loads(str(path)).finish().calculate()
    computed = {
        str(key).upper(): cells.value[0, 0]
        for key, cells in solution.items()
        if hasattr(cells, "value") and cells.value.shape == (1, 1)
    }
    values: dict[str, dict[str, Any]] = {}
    for sheet in workbook.worksheets:
        values[sheet.title] = {
            cell.coordinate: computed[f"'[RECALCULATED.XLSX]{sheet.title.upper()}'!{cell.coordinate}"]
            for row in sheet.iter_rows()
            for cell in row
            if cell.data_type == "f"
        }
    return values


def stored_values(content: bytes) -> dict[str, dict[str, Any]]:
    formulas_book = load_workbook(io.BytesIO(content))
    values_book = load_workbook(io.BytesIO(content), data_only=True)
    return {
        sheet.title: {
            cell.coordinate: values_book[sheet.title][cell.coordinate].value
            for row in sheet.iter_rows()
            for cell in row
            if cell.data_type == "f"
        }
        for sheet in formulas_book.worksheets
    }


def assert_same(computed: dict[str, dict[str, Any]], stored: dict[str, dict[str, Any]]) -> None:
    assert computed.keys() == stored.keys()
    for title, cells in computed.items():
        for address, value in cells.items():
            expected = stored[title][address]
            if isinstance(expected, (int, float)):
                assert float(value) == pytest.approx(expected, abs=1e-9), (title, address)
            else:
                assert (value or None) == (expected or None), (title, address)


# ------------------------------------------------------- the examiners' own sheet


def test_the_reference_students_score_what_the_examiners_sheet_says(tmp_path) -> None:
    content = render_workbook(reference_exam().sheet())
    workbook = load_workbook(io.BytesIO(content))
    assert workbook.sheetnames == ["Summary", "Session 1", "Session 2"]
    computed = recalculate(workbook, tmp_path)
    assert_same(computed, stored_values(content))

    failed = {}
    for title, session in zip(workbook.sheetnames[1:], REFERENCE["sessions"], strict=True):
        sheet, values = workbook[title], computed[title]
        rows = [row_of(sheet, label) for label in ("Score", "Final Score", "Result")]
        analytical, final, result = rows
        communication = next(row for row in range(analytical + 1, final) if str(sheet.cell(row, 1).value).startswith("Score"))
        assert len(session["students"]) == 24
        for column, student in enumerate(session["students"], start=2):
            cells = [sheet.cell(row, column).coordinate for row in (analytical, communication, final)]
            # The reference stores ten significant figures.
            assert [float(values[cell]) for cell in cells] == pytest.approx(student["scores"], abs=1e-7)
        failed[title] = [
            sheet.cell(result, column).column_letter
            for column in range(2, 26)
            if values[sheet.cell(result, column).coordinate] != Verdict.PASS
        ]
    # The three the human reviewers failed, each for a missed critical criterion.
    assert failed == {"Session 1": [], "Session 2": ["C", "I", "U"]}


def test_a_corrected_mark_reaches_the_tab_the_summary_and_the_statistics(tmp_path) -> None:
    workbook = reference_exam().workbook()
    tab, summary = workbook["Session 1"], workbook["Summary"]
    critical = next(r for r in range(1, 30) if "[CRITICAL CRITERIA]" in str(tab.cell(r, 1).value))
    assert tab.cell(critical, 2).value == "Yes"
    tab.cell(critical, 2).value = "No"
    values = recalculate(workbook, tmp_path)
    assert values["Session 1"][f"B{row_of(tab, 'Result')}"] == Verdict.FAIL
    assert values["Session 1"][f"B{row_of(tab, 'Critical criteria missed')}"] == 1
    assert float(values["Summary"]["D4"]) == pytest.approx(0.9)
    assert (values["Summary"]["G4"], values["Summary"]["H4"]) == (1, Verdict.FAIL)
    overall = row_of(summary, "All students")
    assert float(values["Summary"][f"I{overall}"]) == pytest.approx(44 / 48)
    assert values["Summary"][f"J{overall}"] == 4


# ------------------------------------------------------------- awkward sessions


def awkward_exam() -> Exam:
    exam = Exam()
    exam.clips["r1"] = [
        {"id": "gap", "kind": "intermission"},
        *({"id": f"clip-{item}", "kind": "session"} for item in ("a", "never-scored", "b", "c", "d")),
    ]
    both = {"content": "YNYYY", "critical": (2,), "communication": "AMS", "recording": "r1", "name": "=1+1 [run/1]"}
    exam.add("b", **{**both, "content": "YYYYY"}, keep_start_stop={"keep": "=HYPERLINK(\"x\")", "start": "-Ask", "stop": None})
    exam.add("a", **both, communication_comment="+Good")
    exam.add("c", recording="r1", name="=1+1 [run/1]", content="YY?YY", critical=(2,))  # one mark and Part 2 missing
    exam.add("d", recording="r1", name="=1+1 [run/1]", communication="AMS")  # Part 1 missing
    scale = {"All": 10, "Most": 6, "Some": 3, "None": 1}
    exam.add("e", recording="r2", name="=1+1 [RUN/1]", content="YY", labels="Other", communication="MSNM", scoring_scale=scale, pass_threshold=30)
    exam.add("f", recording="r2", name="=1+1 [RUN/1]", content="YYN", labels="Different", communication="AAAM", scoring_scale=scale, pass_threshold=30)
    return exam


def test_every_stored_value_is_what_the_formula_recalculates_to(tmp_path) -> None:
    content = render_workbook(awkward_exam().sheet())
    assert_same(recalculate(load_workbook(io.BytesIO(content)), tmp_path), stored_values(content))


def test_a_missing_mark_is_blank_and_the_student_incomplete() -> None:
    sheet = awkward_exam().sheet()
    tab = sheet.sessions[0].tabs[0]
    marks = {student.number: grade(tab, student) for student in tab.students}
    assert list(marks) == [1, 3, 4, 5]
    assert (marks[4].analytical, marks[4].communication, marks[4].final, marks[4].verdict) == (None, None, None, Verdict.INCOMPLETE)
    assert marks[5].analytical is None and marks[5].communication == pytest.approx(6 / 9)
    assert marks[5].verdict is Verdict.INCOMPLETE
    assert marks[1].critical_missed == 1 and marks[1].verdict is Verdict.FAIL
    cell = awkward_exam().workbook()["=1+1 -run-1-"].cell(8, 4)  # student 4, third criterion
    assert cell.value is None


def test_another_scale_and_pass_mark_decide_the_communication_result() -> None:
    session = awkward_exam().sheet().sessions[1]
    (e_tab, f_tab) = session.tabs
    assert grade(e_tab, e_tab.students[0]).communication == pytest.approx(16 / 40)
    assert grade(e_tab, e_tab.students[0]).verdict is Verdict.FAIL
    assert grade(f_tab, f_tab.students[0]).communication == pytest.approx(36 / 40)
    assert grade(f_tab, f_tab.students[0]).verdict is Verdict.PASS
    assert e_tab.communication and e_tab.communication.pass_share == (30, 40)


def test_one_recording_with_two_rubrics_is_two_tabs_and_one_line_of_statistics() -> None:
    workbook = awkward_exam().workbook()
    assert workbook.sheetnames == ["Summary", "=1+1 -run-1-", "=1+1 -RUN-1- (2)", "=1+1 -RUN-1- (3)"]
    summary = workbook["Summary"]
    start, by_part = row_of(summary, "Statistics (final"), row_of(summary, "Statistics by part")
    lines = [summary.cell(row, 1).value for row in range(start + 2, by_part)]
    assert lines == ["=1+1 [run/1]", "=1+1 [RUN/1]", "All students", None]


def test_each_part_is_passed_or_failed_on_its_own() -> None:
    (first, second) = awkward_exam().sheet().sessions
    results = {
        student.number: (marks.analytical_result, marks.communication_result)
        for student in first.tabs[0].students
        for marks in [grade(first.tabs[0], student)]
    }
    assert results == {
        1: (Verdict.FAIL, Verdict.PASS),  # 0.8, but the critical criterion is missed
        3: (Verdict.PASS, Verdict.PASS),
        4: (None, None),
        5: (None, Verdict.PASS),  # no analytical result: that part is blank, the other still counts
    }
    (failed, passed) = (grade(tab, tab.students[0]) for tab in second.tabs)
    assert (failed.communication_result, passed.communication_result) == (Verdict.FAIL, Verdict.PASS)


def test_the_summary_says_how_the_cohort_did_on_each_part(tmp_path) -> None:
    workbook = awkward_exam().workbook()
    summary = workbook["Summary"]
    values = recalculate(workbook, tmp_path)["Summary"]
    assert [summary.cell(3, column).value for column in (9, 10)] == ["Analytical pass/fail", "Communication pass/fail"]
    # Students 1, 3, 4, 5 of the first recording, then e and f, whose rubric passes at 30 of 40.
    assert [values[f"I{row}"] or None for row in range(4, 10)] == ["FAIL", "PASS", None, None, "PASS", "PASS"]
    assert [values[f"J{row}"] or None for row in range(4, 10)] == ["PASS", "PASS", None, "PASS", "FAIL", "PASS"]

    header = row_of(summary, "Statistics by part") + 1
    assert [summary.cell(header, column).value for column in range(1, 10)] == [
        "Part", None, "n", "Mean", "SD (sample)", "Median", "Min", "Max", "Pass rate",
    ]
    analytical, communication = header + 1, header + 2
    assert [summary.cell(row, 1).value for row in (analytical, communication)] == ["Analytical", "Communication"]
    read = {row: [float(values[f"{column}{row}"]) for column in "CDFGHI"] for row in (analytical, communication)}
    # n, mean, median, min, max, pass rate, over the students who have that part's score.
    assert read[analytical] == pytest.approx([4, (0.8 + 1 + 1 + 2 / 3) / 4, 0.9, 2 / 3, 1, 3 / 4])
    assert read[communication] == pytest.approx([5, (3 * 6 / 9 + 16 / 40 + 36 / 40) / 5, 6 / 9, 16 / 40, 36 / 40, 4 / 5])


def test_a_score_exactly_at_the_pass_mark_passes_its_part(tmp_path) -> None:
    exam = Exam()
    for student, marks in (("at", "AAAMNNN"), ("below", "AAASNNN")):  # 11 and 10 of 21
        exam.add(student, recording="r1", name="One", content="YN", communication=marks, pass_threshold=11)
    exam.add("other", recording="r2", name="Two", content="NN", communication="MSS", pass_threshold=4)  # 4 of 9
    values = recalculate(exam.workbook(), tmp_path)["Summary"]
    assert [values[f"J{row}"] for row in (4, 5, 6)] == ["PASS", "FAIL", "PASS"]
    assert [values[f"I{row}"] for row in (4, 5, 6)] == ["PASS", "PASS", "FAIL"]


def test_text_that_looks_like_a_formula_stays_text() -> None:
    workbook = awkward_exam().workbook()
    tab = workbook["=1+1 -run-1-"]
    keep, start = row_of(tab, "Areas student did well"), row_of(tab, "Areas student can improve")
    found = [tab.cell(keep, 3), tab.cell(start, 3), tab.cell(row_of(tab, "[Optional] Please"), 2), workbook["Summary"]["A4"]]
    assert [cell.value for cell in found] == ['=HYPERLINK("x")', "-Ask", "+Good", "=1+1 [run/1]"]
    assert {cell.data_type for cell in found} == {"s"}


def test_a_single_recording_has_one_tab_and_no_summary_and_names_nobody() -> None:
    exam = Exam().add("a", recording="r", name="Run 1", content="YN", communication="AA")
    workbook = exam.workbook()
    assert workbook.sheetnames == ["Run 1"]
    texts = [str(cell.value) for row in workbook["Run 1"].iter_rows() for cell in row if cell.value is not None]
    assert "1 of 1" in texts
    assert not any("Never Shown" in text or "Student ID" in text or "First Name" in text for text in texts)


def test_single_student_uploads_are_grouped_by_topic() -> None:
    exam = Exam()
    for index, topic in enumerate(("Cough", "Rash", "Cough", "cough"), start=1):
        exam.add(f"u{index}", name=f"Upload {index}", content="YY", communication="AA", topic=topic)
    exam.add("r", recording="rec", name="Run", content="YY", communication="AA")
    sheet = exam.sheet()
    assert [session.title for session in sheet.sessions] == ["Cough", "Upload 2", "Run"]
    cough = sheet.sessions[0].tabs[0]
    assert [(s.number, s.session_name) for s in cough.students] == [(1, "Upload 1"), (2, "Upload 3"), (3, "Upload 4")]
    assert cough.session_size == 3
    assert sheet.has_summary


@pytest.mark.parametrize(("students", "criteria"), [(1, 8), (60, 12)])
def test_the_tab_grows_with_students_and_criteria(tmp_path, students: int, criteria: int) -> None:
    exam = Exam()
    for index in range(1, students + 1):
        exam.add(f"s{index}", recording="r", name="Run", content="Y" * (criteria - 1) + "N", communication="AMSNAMS")
    workbook = exam.workbook()
    tab = workbook["Run"]
    assert tab.cell(4, students + 1).value == f"{students} of {students}"
    values = recalculate(workbook, tmp_path)["Run"]
    last = tab.cell(row_of(tab, "Score"), students + 1).coordinate
    assert float(values[last]) == pytest.approx((criteria - 1) / criteria)


# ------------------------------------------------------------------- small rules


def test_a_students_number_is_their_place_in_the_recording() -> None:
    clips = [{"id": "1"}, {"id": "gap", "kind": "intermission"}, {"id": "2", "kind": "session"}, {"id": "3"}]
    assert student_numbers(clips, ["3", "1"]) == ([3, 1], 3)
    assert student_numbers(clips, ["2", "recut-away"]) == ([2, 4], 4)
    assert student_numbers([], ["x", None]) == ([1, 2], 2)


@pytest.mark.parametrize(
    ("file_name", "topic"),
    [
        ("2026-PHR-OSCE-Case-12-Chronic-Cough.pdf", "Chronic Cough"),
        ("Tinea pedis.PDF", "Tinea pedis"),
        ("OSCE_Case_3_Rash.pdf", "Rash"),
        (None, ""),
    ],
)
def test_topic_of(file_name: str | None, topic: str) -> None:
    assert topic_of(file_name) == topic


def test_tab_names_are_ones_excel_accepts() -> None:
    long = "Constipation morning session, room 1"
    names = tab_names([long, long.upper(), "a:b/c", "'quoted'", "", "summary", "History"], reserved=["Summary"])
    assert names == [
        "Constipation morning session, r", "CONSTIPATION MORNING SESSIO (2)", "a-b-c", "quoted", "Session",
        "summary (2)", "History (2)",
    ]
    assert all(len(name) <= 31 for name in names)


# ----------------------------------------------------------- database and route


async def seed(db: OrmDatabase) -> None:
    await add_recording(db, "rec", "Run 1", "2026-01-10 08:00:00")
    for child, student, created in (("second", "Ann", "2026-01-10 08:00:00"), ("first", "Ben", "2026-01-10 09:00:00")):
        await add_result(db, assessment_id=child, student=student, result_type="content", created=created, parent="rec",
                         criteria=[crit("Washes hands", 1, passed=True, critical=True), crit("Asks", 0, passed=False)])
        await add_result(db, assessment_id=child, student=student, result_type="communication", created=created, parent="rec",
                         criteria=[crit("Rapport", 4, 4, score_label="All"), crit("Listens", 2, 4, score_label="Some")])
    async with db.transaction() as session:
        recording = await session.get(SessionRecord, "rec")
        recording.payload = {"outputs": {"videoClips": [{"id": "k1", "kind": "session"}, {"id": "k2", "kind": "session"}]}}
        for child, clip in (("first", "k1"), ("second", "k2")):
            assessment = await session.get(AssessmentSessionRecord, child)
            assessment.case_study_file_name = "Case-2-Rash.pdf"
            assessment.payload_json = {"clipSource": {"clipId": clip}}
        content = await session.get(AssessmentResultRecord, "res-first-content")
        content.payload_json = {"keep_start_stop": {"keep": "Good opening", "start": "", "stop": ""}}
        for child, comment in (("first", "Warm"), ("second", "")):
            communication = await session.get(AssessmentResultRecord, f"res-{child}-communication")
            communication.payload_json = {
                "overall_summary": comment, "scoring_scale": {"All": 4, "Most": 3, "Some": 2, "None": 1},
                "scoring_summary": {"pass_threshold": 6},
            }


def export(tmp_path: Path, **filter_fields: Any) -> Worksheet:
    async def _run() -> bytes:
        database, service = make_service(tmp_path)
        await seed(database)
        try:
            return await service.export_mark_sheet(ResultsExportFilter(**filter_fields))
        finally:
            await database.shutdown()

    return load_workbook(io.BytesIO(asyncio.run(_run())), data_only=True).worksheets[0]


def test_the_stored_sheets_supply_order_feedback_and_scale(tmp_path) -> None:
    tab = export(tmp_path, session_ids=("first",))
    assert (tab["B4"].value, tab["C4"].value) == ("1 of 2", None)  # its place, not its position in the filter
    assert tab.cell(row_of(tab, "Areas student did well"), 2).value == "Good opening"
    assert tab.cell(row_of(tab, "[Optional] Please"), 2).value == "Warm"
    assert tab.cell(row_of(tab, "Final Score"), 2).value == pytest.approx(0.5 * 50 + 6 / 8 * 50)
    assert tab.cell(row_of(tab, "Pass mark"), 2).value == pytest.approx(6 / 8)
    assert tab.cell(row_of(tab, "Result"), 2).value == Verdict.PASS


def test_an_empty_or_oversized_selection_is_refused(tmp_path, monkeypatch) -> None:
    with pytest.raises(AppError, match="No scored sessions") as refusal:
        export(tmp_path, root_session_ids=("nothing",))
    assert refusal.value.status_code == 422
    monkeypatch.setattr(assessment_service, "MAX_MARK_SHEET_ROWS", 3)
    with pytest.raises(AppError, match="Narrow the filter"):
        export(tmp_path)


def test_the_route_serves_the_workbook(tmp_path) -> None:
    client = build_test_client(tmp_path)
    client.app.include_router(analytics.router, prefix="/api")
    assert client.get("/api/analytics/export?format=xlsx").status_code == 401
    asyncio.run(seed(client.app.state.container.orm_database))
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    response = client.get("/api/analytics/export", params={"format": "xlsx", "rootSessionIds": "rec"})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert response.headers["content-disposition"].endswith('.xlsx"')
    assert load_workbook(io.BytesIO(response.content)).sheetnames == ["Run 1"]
