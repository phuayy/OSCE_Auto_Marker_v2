"""The examiners' mark-sheet workbook: one tab per recording, laid out like the
school's sheet and scored with formulas, and a summary first when there is
more than one recording."""

from __future__ import annotations

import asyncio
import io
import shutil
import subprocess
from datetime import UTC, datetime
from typing import Any

import openpyxl
import pytest

from app.api.routes import analytics
from app.database.models import SessionRecord
from app.domain.mark_sheet_workbook import (
    SUMMARY_SHEET_TITLE,
    XLSX_MEDIA_TYPE,
    MarkSheetResultRow,
    assemble_recordings,
    build_workbook,
    communication_scale,
    sheet_title,
    workbook_bytes,
)
from app.domain.results_export import ResultsExportFilter
from app.services import assessment_service
from tests.test_results_export import make_service, seed_exam
from tests.test_routes import build_test_client

GENERATED = datetime(2026, 10, 7, 9, 0, tzinfo=UTC)


def content(index: int, label: str, passed: bool | None, critical: bool = False) -> dict[str, Any]:
    return {"criterion_index": index, "label": label, "passed": passed, "is_critical": critical}


def level(index: int, label: str, score_label: str) -> dict[str, Any]:
    return {"criterion_index": index, "label": label, "score_label": score_label}


def result(
    recording: str,
    session: str,
    result_type: str,
    criteria: list[dict[str, Any]],
    sheet: dict[str, Any] | None = None,
    *,
    clip: str | None = None,
    assessed: str = "2026-10-07T01:00:00Z",
    recording_created: str = "2026-10-07T00:00:00Z",
) -> MarkSheetResultRow:
    return MarkSheetResultRow(
        recording_id=recording,
        recording_name=f"Session {recording}",
        recording_created_at=recording_created,
        session_id=session,
        student_name=f"Student {session}",
        assessed_at=assessed,
        clip_id=clip,
        clip_label=clip and f"Clip {clip}",
        result_type=result_type,
        sheet=sheet or {},
        criteria=tuple(criteria),
    )


COMM_LEVELS = ("All", "Most", "All", "Some", "All", "None", "Most")  # 3+2+3+1+3+0+2 = 14 of 21
SCALE = {"scoring_scale": {"All": 3, "Most": 2, "Some": 1, "None": 0}, "scoring_summary": {"pass_threshold": 11}}


def student_rows(recording: str, session: str, *, yes: tuple[bool, ...], critical_yes: bool = True, **kwargs) -> list:
    criteria = [content(i + 1, f"Criterion {i + 1}", value) for i, value in enumerate(yes)]
    criteria.append(content(len(yes) + 1, "Recommends loperamide", critical_yes, critical=True))
    feedback = {"keep_start_stop": {"keep": "Keep it", "start": "Start it", "stop": "Stop it"}, "overall_summary": "Fine"}
    return [
        result(recording, session, "content", criteria, feedback, **kwargs),
        result(
            recording, session, "communication",
            [level(i + 1, f"Communication {i + 1}", value) for i, value in enumerate(COMM_LEVELS)], SCALE, **kwargs,
        ),
    ]


def exam() -> list:
    return [
        *student_rows("A", "a1", yes=(True, True, False), clip="late", recording_created="2026-10-07T05:00:00Z"),
        *student_rows("A", "a2", yes=(False, False, False), clip="early", recording_created="2026-10-07T05:00:00Z"),
        *student_rows("B", "b1", yes=(True, True, True), critical_yes=False, recording_created="2026-10-07T01:00:00Z"),
    ]


def load(recordings) -> openpyxl.Workbook:
    return openpyxl.load_workbook(io.BytesIO(workbook_bytes(recordings, GENERATED)))


def row_of(ws, title_start: str) -> int:
    for row in range(1, ws.max_row + 1):
        value = ws.cell(row, 1).value
        if isinstance(value, str) and value.startswith(title_start):
            return row
    raise AssertionError(f"no row titled {title_start!r}")


# ------------------------------------------------------------------- assembly


def test_recordings_are_in_date_order_and_students_in_clip_order() -> None:
    recordings = assemble_recordings(exam(), {"A": {"early": 10.0, "late": 600.0}})
    assert [r.recording_id for r in recordings] == ["B", "A"]
    assert [s.session_id for s in recordings[1].students] == ["a2", "a1"]


def test_students_with_no_clip_position_follow_assessment_time() -> None:
    rows = [
        *student_rows("A", "second", yes=(True,), assessed="2026-10-07T02:00:00Z"),
        *student_rows("A", "first", yes=(True,), assessed="2026-10-07T01:00:00Z"),
    ]
    assert [s.session_id for s in assemble_recordings(rows)[0].students] == ["first", "second"]


def test_communication_scale_is_the_sheets_own_else_the_default() -> None:
    assert communication_scale({"scoring_scale": {"all": 4, "MOST": 3, "Some": 1, "None": 0}}) == {
        "All": 4.0, "Most": 3.0, "Some": 1.0, "None": 0.0,
    }
    assert communication_scale({"scoring_scale": {"All": "x"}}) == {"All": 3, "Most": 2, "Some": 1, "None": 0}
    assert communication_scale({}) == {"All": 3, "Most": 2, "Some": 1, "None": 0}


def test_sheet_titles_are_legal_and_unique() -> None:
    taken = {"summary"}
    assert sheet_title("Summary", taken, "Session 1") == "Summary (2)"
    assert sheet_title("Blue 1: Diarrhoea [AM]?/x", taken, "Session 2") == "Blue 1 Diarrhoea AM x"
    long_name = "A" * 40
    assert sheet_title(long_name, taken, "S") == "A" * 31
    assert sheet_title(long_name.lower(), taken, "S") == "a" * 27 + " (2)"
    assert sheet_title("  ", taken, "Session 9") == "Session 9"


# ---------------------------------------------------------------------- tabs


def test_one_recording_is_one_tab_and_no_summary() -> None:
    wb = load(assemble_recordings(student_rows("A", "a1", yes=(True,))))
    visible = [ws.title for ws in wb.worksheets if ws.sheet_state == "visible"]
    assert visible == ["Session A"]


def test_several_recordings_open_on_a_summary_then_one_tab_each() -> None:
    wb = load(assemble_recordings(exam()))
    visible = [ws.title for ws in wb.worksheets if ws.sheet_state == "visible"]
    assert visible == [SUMMARY_SHEET_TITLE, "Session B", "Session A"]
    assert wb.active.title == SUMMARY_SHEET_TITLE


def test_a_tab_is_the_reference_sheets_shape_with_students_as_columns() -> None:
    ws = load(assemble_recordings(exam()))["Session A"]
    assert [ws.cell(r, 1).value for r in (1, 2, 3)] == ["Review 1", "Review 2", "PASS/FAIL after review"]
    assert [ws.cell(4, c).value for c in (2, 3)] == ["1 of 2", "2 of 2"]
    assert [ws.cell(5, c).value for c in (2, 3)] == ["Student a1", "Student a2"]
    assert ws.cell(8, 1).value == "Part 1 of 4: Analytical"
    assert ws.cell(9, 1).value == "1. Criterion 1"
    assert ws.cell(12, 1).value == "[CRITICAL CRITERIA] 4. Recommends loperamide"
    assert [ws.cell(9, 2).value, ws.cell(11, 2).value] == ["Yes", "No"]
    comm = row_of(ws, "Part 2 of 4")
    assert ws.cell(comm + 1, 2).value == "ALL performance indicators CONSISTENTLY AT THE EXPECTED LEVEL"
    assert ws.cell(comm + 6, 2).value == "NONE of the performance indicators CONSISTENTLY AT THE EXPECTED LEVEL"
    assert ws.cell(row_of(ws, "Areas student did well"), 2).value == "Keep it"
    assert ws.cell(row_of(ws, "Would you feel comfortable"), 2).value is None


def test_scores_are_formulas_over_the_marks() -> None:
    ws = load(assemble_recordings(exam()))["Session A"]
    score = ws.cell(row_of(ws, "Score\n(Pass if ≥0.5"), 2).value
    assert score == '=IF(COUNTA(B9:B12)=0,"",COUNTIF(B9:B12,"Yes")/COUNTA(B9:B12))'
    p1 = row_of(ws, "Part 1 result")
    assert ws.cell(p1, 2).value == f'=IF(B{p1 - 1}="","",IF(AND(B{p1 - 1}>=0.5,B12="Yes"),"Pass","Fail"))'
    p2 = row_of(ws, "Part 2 result")
    assert ws.cell(p2, 2).value.endswith(f'>=11/(COUNTA(B{p2 - 8}:B{p2 - 2})*3),"Pass","Fail"))')
    final = row_of(ws, "Final Score")
    assert ws.cell(final, 2).value.endswith(f"B{p1 - 1}*50+B{p2 - 1}*50)")


def test_free_text_that_looks_like_a_formula_stays_text() -> None:
    rows = [result("A", "a1", "content", [content(1, '=HYPERLINK("http://x")', True)],
                   {"overall_summary": "+1 cmd|' /C calc'!A0"})]
    wb = openpyxl.load_workbook(io.BytesIO(workbook_bytes(assemble_recordings(rows), GENERATED)))
    ws = wb["Session A"]
    assert ws.cell(9, 1).data_type == "s"
    assert ws.cell(9, 1).value.startswith("1. =HYPERLINK")
    summary = ws.cell(row_of(ws, "Summary of the student"), 2)
    assert summary.data_type == "s" and summary.value.startswith("+1 cmd")


def test_a_recording_with_two_case_studies_keeps_each_criterion_on_its_own_row() -> None:
    rows = [
        result("A", "a1", "content", [content(1, "Asks about pain", True)]),
        result("A", "a2", "content", [content(1, "Checks inhaler", False)]),
    ]
    ws = build_workbook(assemble_recordings(rows), GENERATED)["Session A"]
    assert [ws.cell(9, 1).value, ws.cell(10, 1).value] == ["1. Asks about pain", "1. Checks inhaler"]
    assert [ws.cell(9, 2).value, ws.cell(10, 2).value, ws.cell(9, 3).value, ws.cell(10, 3).value] == [
        "Yes", None, None, "No",
    ]


def test_a_student_missing_a_part_has_no_final_score() -> None:
    ws = build_workbook(assemble_recordings([result("A", "a1", "content", [content(1, "X", True)])]), GENERATED)[
        "Session A"
    ]
    assert ws.cell(row_of(ws, "Final Score"), 2).value is None
    assert ws.cell(row_of(ws, "Part 2 result"), 2).value is None


def test_the_summary_points_at_each_students_tab() -> None:
    ws = load(assemble_recordings(exam()))[SUMMARY_SHEET_TITLE]
    header = row_of(ws, "No.")
    titles = [ws.cell(header, c).value for c in range(1, 11)]
    assert titles[:4] == ["No.", "Session", "Student", "Clip"]
    first = header + 1
    assert [ws.cell(first + i, 3).value for i in range(3)] == ["Student b1", "Student a1", "Student a2"]
    final_col = titles.index("Final score") + 1
    tab = ws.parent["Session B"]
    assert ws.cell(first, final_col).value == f"='Session B'!B{row_of(tab, 'Final Score')}"
    sessions = row_of(ws, "By session") + 2
    assert [ws.cell(sessions, 1).value, ws.cell(sessions + 1, 1).value] == ["Session B", "Session A"]


SOFFICE = shutil.which("soffice") or shutil.which("libreoffice")


@pytest.mark.skipif(SOFFICE is None, reason="LibreOffice is not installed")
def test_the_formulas_compute_the_reference_sheets_numbers(tmp_path) -> None:
    source = tmp_path / "marks.xlsx"
    source.write_bytes(workbook_bytes(assemble_recordings(exam()), GENERATED))
    out = tmp_path / "calc"
    subprocess.run(
        [SOFFICE, "--headless", "--calc", "--convert-to", "xlsx", "--outdir", str(out), str(source)],
        check=True, capture_output=True, timeout=120,
    )
    wb = openpyxl.load_workbook(out / "marks.xlsx", data_only=True)
    a = wb["Session A"]
    p1, p2, final, overall = (row_of(a, t) for t in ("Part 1 result", "Part 2 result", "Final Score", "Overall result"))
    # a1: 3 Yes of 4 with the critical one Yes; communication 14 of 21.
    assert a.cell(p1 - 1, 2).value == pytest.approx(0.75)
    assert [a.cell(p1, 2).value, a.cell(p2, 2).value, a.cell(overall, 2).value] == ["Pass", "Pass", "Pass"]
    assert a.cell(final, 2).value == pytest.approx(0.75 * 50 + 14 / 21 * 50)
    # a2: 1 Yes of 4 fails Part 1, so the student fails overall.
    assert [a.cell(p1, 3).value, a.cell(overall, 3).value] == ["Fail", "Fail"]
    # b1: every ordinary criterion Yes but the critical one No — a fail.
    b = wb["Session B"]
    assert b.cell(row_of(b, "Part 1 result"), 2).value == "Fail"
    summary = wb[SUMMARY_SHEET_TITLE]
    stats = row_of(summary, "Students scored")
    assert summary.cell(stats, 4).value == 3
    assert summary.cell(row_of(summary, "Passed"), 4).value == 1
    assert summary.cell(row_of(summary, "Pass rate"), 4).value == pytest.approx(1 / 3)


# --------------------------------------------------------------- repository


async def seed_with_feedback(db) -> None:
    await seed_exam(db)
    async with db.transaction() as session:
        recording = await session.get(SessionRecord, "rec1")
        recording.payload = {"outputs": {"videoClips": [{"id": "clip-b", "start": 5}, {"id": "clip-a", "start": 90}]}}
    from app.database.models import AssessmentResultRecord, AssessmentSessionRecord

    async with db.transaction() as session:
        for assessment_id, clip in (("c1", "clip-a"), ("c2", "clip-b")):
            row = await session.get(AssessmentSessionRecord, assessment_id)
            row.payload_json = {"clipSource": {"clipId": clip, "label": clip.upper()}}
        res = await session.get(AssessmentResultRecord, "res-c1-content")
        res.payload_json = {"keep_start_stop": {"keep": "K", "start": "S", "stop": "T"}}


def test_the_repository_reads_marks_feedback_and_clip_order(tmp_path) -> None:
    async def _run():
        database, service = make_service(tmp_path)
        await seed_with_feedback(database)
        try:
            return await service.repository.read_mark_sheet_rows(ResultsExportFilter(root_session_ids=("rec1",)))
        finally:
            await database.shutdown()

    rows, positions = asyncio.run(_run())
    assert positions == {"rec1": {"clip-b": 5.0, "clip-a": 90.0}}
    recordings = assemble_recordings(rows, positions)
    assert len(recordings) == 1
    ann, ben = sorted(recordings[0].students, key=lambda s: s.name)
    assert [s.name for s in recordings[0].students] == ["Ben", "Ann"]
    assert ann.clip_label == "CLIP-A"
    assert ann.content.keep == "K"
    assert [c.mark for c in ann.content.criteria] == ["Yes", "No"]
    assert [c.critical for c in ann.content.criteria] == [False, True]
    assert [c.mark for c in ann.communication.criteria] == ["All", "Most"]


def test_an_empty_or_oversized_workbook_is_refused(tmp_path, monkeypatch) -> None:
    async def _run(filter_: ResultsExportFilter):
        database, service = make_service(tmp_path)
        await seed_exam(database)
        try:
            return await service.build_mark_sheet_workbook(filter_)
        finally:
            await database.shutdown()

    from app.core.exceptions import AppError

    with pytest.raises(AppError, match="nothing to export"):
        asyncio.run(_run(ResultsExportFilter(root_session_ids=("nope",))))
    monkeypatch.setattr(assessment_service, "MAX_WORKBOOK_RESULTS", 2)
    with pytest.raises(AppError, match="Narrow the filter"):
        asyncio.run(_run(ResultsExportFilter()))


# --------------------------------------------------------------------- route


@pytest.fixture
def client(tmp_path):
    test_client = build_test_client(tmp_path)
    test_client.app.include_router(analytics.router, prefix="/api")
    asyncio.run(seed_exam(test_client.app.state.container.orm_database))
    token = test_client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    test_client.headers["Authorization"] = f"Bearer {token}"
    return test_client


def test_the_route_serves_a_workbook_attachment(client) -> None:
    response = client.get("/api/analytics/export/workbook", params=[("rootSessionIds", "rec1"), ("rootSessionIds", "s3")])
    assert response.status_code == 200
    assert response.headers["content-type"] == XLSX_MEDIA_TYPE
    today = datetime.now(UTC).date().isoformat()
    assert response.headers["content-disposition"] == f'attachment; filename="osce-mark-sheets-{today}.xlsx"'
    wb = openpyxl.load_workbook(io.BytesIO(response.content))
    assert [ws.title for ws in wb.worksheets if ws.sheet_state == "visible"] == ["Summary", "Constipation", "Asthma"]


def test_the_route_with_one_recording_has_one_tab(client) -> None:
    response = client.get("/api/analytics/export/workbook", params={"rootSessionIds": "s3"})
    wb = openpyxl.load_workbook(io.BytesIO(response.content))
    assert [ws.title for ws in wb.worksheets if ws.sheet_state == "visible"] == ["Asthma"]


@pytest.mark.parametrize(
    "params", [{"from": "yesterday"}, {"from": "2026-02-01", "to": "2026-01-01"}, {"rootSessionIds": "missing"}],
)
def test_the_route_rejects_a_bad_or_empty_request_with_422(client, params) -> None:
    response = client.get("/api/analytics/export/workbook", params=params)
    assert response.status_code == 422
    assert response.json()["error"]


def test_the_route_requires_a_signed_in_account(client) -> None:
    client.headers.pop("Authorization")
    assert client.get("/api/analytics/export/workbook").status_code == 401

