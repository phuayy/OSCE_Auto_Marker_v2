"""The examiners' mark-sheet workbook: one tab per recording, a summary first.

This is the Excel twin of the paper/Sheets mark sheet an OSCE team keeps per
exam session (the PHR1012 "Blue 1 Diarrhoea" sheet is the reference). That
sheet is laid out *sideways*: the criteria run down column A and every student
is a column, and it is scored with formulas so a reviewer who changes a mark
sees the score follow. This module keeps both properties:

* **One tab per recording.** A recording (a long upload split into clips, or a
  standard upload) is what the school calls a session; its scored clips are the
  students, in the order they appear in the recording.
* **Formulas, not numbers.** Part 1 is ``COUNTIF(..., "Yes") / COUNTA(...)``,
  Part 2 maps the four communication levels to the rubric's own points, and the
  final score is ``Part 1 x 50 + Part 2 x 50`` — the reference sheet's rule. The
  pass rules are the scorers' own (``content_marking.compute_scoring_summary``:
  at least half Yes and every critical criterion Yes; communication: the
  rubric's pass mark), written as formulas over the cells, so a reviewed mark
  re-decides the result.
* **A summary first, only when there is more than one tab.** Students marked
  against different case studies have different criteria, so the summary
  carries marks only — each student's Part 1, Part 2 and final score — as
  references to their tab, plus the cohort statistics over them.

Everything here is pure: the repository supplies the rows, :func:`assemble_recordings`
turns them into :class:`MarkSheetRecording` values, and :func:`build_workbook`
lays those out. Free text (rubric wording, names, feedback) is always written
as text, never as a formula, whatever it starts with.
"""

from __future__ import annotations

import io
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE, Cell
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter, quote_sheetname
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.worksheet import Worksheet

# More scored results than this and the workbook is refused rather than built:
# it is assembled in memory, and an export that big wants the per-criterion CSV.
MAX_WORKBOOK_RESULTS = 6_000

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

# The reference sheet's wording for the four communication levels. The app
# stores the short labels; the sheet shows these, and the dropdown offers them.
COMMUNICATION_LEVELS: tuple[tuple[str, str], ...] = (
    ("All", "ALL performance indicators CONSISTENTLY AT THE EXPECTED LEVEL"),
    ("Most", "MOST performance indicators CONSISTENTLY AT THE EXPECTED LEVEL"),
    ("Some", "ONLY SOME performance indicators CONSISTENTLY AT THE EXPECTED LEVEL"),
    ("None", "NONE of the performance indicators CONSISTENTLY AT THE EXPECTED LEVEL"),
)
_LEVEL_TEXT = {short.lower(): text for short, text in COMMUNICATION_LEVELS}
DEFAULT_COMMUNICATION_SCALE: Mapping[str, float] = {"All": 3, "Most": 2, "Some": 1, "None": 0}

SUMMARY_SHEET_TITLE = "Summary"
_LISTS_SHEET_TITLE = "Lists"
_MAX_SHEET_TITLE = 31
_SHEET_TITLE_FORBIDDEN = re.compile(r"[\[\]:*?/\\~']")

YES, NO, PASS, FAIL = "Yes", "No", "Pass", "Fail"


# --------------------------------------------------------------------- values


@dataclass(frozen=True, slots=True)
class MarkSheetCriterion:
    index: int
    label: str
    mark: str | None  # content: "Yes" / "No"; communication: "All" / "Most" / "Some" / "None"
    critical: bool = False


@dataclass(frozen=True, slots=True)
class ContentMarks:
    criteria: tuple[MarkSheetCriterion, ...]
    summary: str | None = None
    keep: str | None = None
    start: str | None = None
    stop: str | None = None


@dataclass(frozen=True, slots=True)
class CommunicationMarks:
    criteria: tuple[MarkSheetCriterion, ...]
    scale: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_COMMUNICATION_SCALE))
    pass_threshold: float | None = None  # in points, as the rubric stores it
    summary: str | None = None


@dataclass(frozen=True, slots=True)
class MarkSheetStudent:
    session_id: str
    name: str
    clip_label: str | None
    assessed_at: str | None  # ISO-8601
    content: ContentMarks | None = None
    communication: CommunicationMarks | None = None


@dataclass(frozen=True, slots=True)
class MarkSheetRecording:
    recording_id: str
    name: str | None
    created_at: str | None  # ISO-8601
    students: tuple[MarkSheetStudent, ...]


@dataclass(frozen=True, slots=True)
class MarkSheetResultRow:
    """One scored result as the repository reads it, criteria included."""

    recording_id: str
    recording_name: str | None
    recording_created_at: str | None
    session_id: str
    student_name: str
    assessed_at: str | None
    clip_id: str | None
    clip_label: str | None
    result_type: str
    sheet: Mapping[str, Any]  # the score sheet's JSON (feedback, scale, summary)
    criteria: tuple[Mapping[str, Any], ...]  # label, passed, score, is_critical, score_label, criterion_index


# ------------------------------------------------------------------- assembly


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _content_mark(item: Mapping[str, Any]) -> str | None:
    passed = item.get("passed")
    if isinstance(passed, bool):
        return YES if passed else NO
    score = item.get("score")
    if isinstance(score, (int, float)):
        return YES if score > 0 else NO
    return None


def _communication_mark(item: Mapping[str, Any]) -> str | None:
    label = _text(item.get("score_label"))
    if label is None:
        return None
    for short, _ in COMMUNICATION_LEVELS:
        if label.lower() == short.lower():
            return short
    return None


def _criteria(rows: Sequence[Mapping[str, Any]], mark) -> tuple[MarkSheetCriterion, ...]:
    return tuple(
        MarkSheetCriterion(
            index=int(item.get("criterion_index") or position),
            label=_text(item.get("label")) or f"Criterion {position}",
            mark=mark(item),
            critical=item.get("is_critical") is True,
        )
        for position, item in enumerate(rows, start=1)
        if item.get("criterion_index") is not None
    )


def communication_scale(sheet: Mapping[str, Any]) -> dict[str, float]:
    """The points per level the sheet was marked with, else the 3/2/1/0 default."""
    raw = sheet.get("scoring_scale")
    if isinstance(raw, Mapping):
        scale: dict[str, float] = {}
        for short, _ in COMMUNICATION_LEVELS:
            for key, value in raw.items():
                if str(key).lower() == short.lower() and isinstance(value, (int, float)) and not isinstance(value, bool):
                    scale[short] = float(value)
        if len(scale) == len(COMMUNICATION_LEVELS) and max(scale.values()) > 0:
            return scale
    return dict(DEFAULT_COMMUNICATION_SCALE)


def _pass_threshold(sheet: Mapping[str, Any]) -> float | None:
    for container in (sheet, sheet.get("scoring_summary") if isinstance(sheet.get("scoring_summary"), Mapping) else {}):
        value = container.get("pass_threshold")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _feedback(sheet: Mapping[str, Any], key: str) -> str | None:
    kss = sheet.get("keep_start_stop")
    return _text(kss.get(key)) if isinstance(kss, Mapping) else None


def assemble_recordings(
    rows: Iterable[MarkSheetResultRow],
    clip_positions: Mapping[str, Mapping[str, float]] | None = None,
) -> list[MarkSheetRecording]:
    """Group result rows into recordings and students.

    Recordings come out in recording-date order (then name, then id). Inside
    one, students follow the recording itself: a clip's start time from
    ``clip_positions[recording_id][clip_id]`` when known, else the time the
    student was assessed — so the sheet reads in the order the exam ran.
    """
    clip_positions = clip_positions or {}
    recordings: dict[str, dict[str, Any]] = {}
    for row in rows:
        recording = recordings.setdefault(
            row.recording_id,
            {"name": row.recording_name, "created_at": row.recording_created_at, "students": {}},
        )
        student = recording["students"].setdefault(
            row.session_id,
            {
                "name": row.student_name,
                "clip_id": row.clip_id,
                "clip_label": row.clip_label,
                "assessed_at": row.assessed_at,
                "content": None,
                "communication": None,
            },
        )
        if row.result_type == "content":
            student["content"] = ContentMarks(
                criteria=_criteria(row.criteria, _content_mark),
                summary=_text(row.sheet.get("overall_summary")),
                keep=_feedback(row.sheet, "keep"),
                start=_feedback(row.sheet, "start"),
                stop=_feedback(row.sheet, "stop"),
            )
        elif row.result_type == "communication":
            student["communication"] = CommunicationMarks(
                criteria=_criteria(row.criteria, _communication_mark),
                scale=communication_scale(row.sheet),
                pass_threshold=_pass_threshold(row.sheet),
                summary=_text(row.sheet.get("overall_summary")),
            )

    def student_order(recording_id: str, session_id: str, student: Mapping[str, Any]) -> tuple:
        start = clip_positions.get(recording_id, {}).get(student["clip_id"] or "")
        return (start is None, start or 0.0, student["assessed_at"] or "", session_id)

    result = [
        MarkSheetRecording(
            recording_id=recording_id,
            name=data["name"],
            created_at=data["created_at"],
            students=tuple(
                MarkSheetStudent(
                    session_id=session_id,
                    name=student["name"],
                    clip_label=student["clip_label"],
                    assessed_at=student["assessed_at"],
                    content=student["content"],
                    communication=student["communication"],
                )
                for session_id, student in sorted(
                    data["students"].items(), key=lambda pair: student_order(recording_id, *pair)
                )
            ),
        )
        for recording_id, data in recordings.items()
    ]
    result.sort(key=lambda rec: (rec.created_at or "", (rec.name or "").casefold(), rec.recording_id))
    return result


# --------------------------------------------------------------------- styles

_BLACK = PatternFill("solid", fgColor="FF000000")
_CREAM = PatternFill("solid", fgColor="FFFFF2CC")
_GREY = PatternFill("solid", fgColor="FFF3F4F6")
_GREEN = PatternFill("solid", fgColor="FFC6EFCE")
_RED = PatternFill("solid", fgColor="FFFFC7CE")
_SECTION_FONT = Font(bold=True, color="FFFFFFFF")
_BOLD = Font(bold=True)
_TITLE_FONT = Font(bold=True, size=14)
_WRAP = Alignment(wrap_text=True, vertical="top")
_THIN = Side(style="thin", color="FFD1D5DB")
_BOX = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def put_text(cell: Cell, value: Any) -> Cell:
    """Write free text as text: never a formula, never an illegal XML character."""
    text = _text(value)
    if text is None:
        cell.value = None
        return cell
    cell.value = ILLEGAL_CHARACTERS_RE.sub("", text)
    cell.data_type = "s"
    return cell


def _formula(cell: Cell, expression: str, number_format: str | None = None) -> Cell:
    cell.value = f"={expression}"
    if number_format:
        cell.number_format = number_format
    return cell


def _quoted(text: str) -> str:
    return '"' + text.replace('"', '""') + '"'


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def sheet_title(name: str | None, taken: set[str], fallback: str) -> str:
    """A legal, unique tab name: Excel forbids ``[]:*?/\\``, caps it at 31
    characters and compares case-insensitively. ``~`` and ``'`` are dropped
    too, so the name is safe to match on in a ``COUNTIF`` criterion and to
    quote in a reference."""
    base = re.sub(r"\s+", " ", _SHEET_TITLE_FORBIDDEN.sub(" ", name or "")).strip() or fallback
    base = base[:_MAX_SHEET_TITLE].strip()
    candidate, number = base, 1
    while candidate.casefold() in taken:
        number += 1
        suffix = f" ({number})"
        candidate = base[: _MAX_SHEET_TITLE - len(suffix)].rstrip() + suffix
    taken.add(candidate.casefold())
    return candidate


def _day(iso: str | None) -> str | None:
    return iso[:10] if iso else None


# -------------------------------------------------------------- recording tab


@dataclass(frozen=True, slots=True)
class StudentCells:
    """Where one student's results live on their tab, for the summary to point at."""

    sheet: str
    column: str
    part1_score: int | None
    part1_result: int | None
    part2_score: int | None
    part2_result: int | None
    final_score: int | None
    overall_result: int | None


def _union_rows(students: Sequence[MarkSheetStudent], part: str) -> list[tuple[int, str, bool]]:
    """The criterion rows a tab needs for one part: every (index, label) any
    student was marked on, in first-seen order. One rubric gives one row per
    criterion; a recording whose case study changed between clips gets each
    criteria set's rows, so no mark lands beside another criterion's wording."""
    keys: dict[tuple[int, str], bool] = {}
    for student in students:
        marks = getattr(student, part)
        for criterion in marks.criteria if marks else ():
            key = (criterion.index, criterion.label)
            keys[key] = keys.get(key, False) or criterion.critical
    return [(index, label, critical) for (index, label), critical in keys.items()]


def _criterion_title(index: int, label: str, critical: bool) -> str:
    # The rubric wording usually carries its own number ("1. Elicits ..."); add
    # one only when it does not, and the reference sheet's critical marker.
    numbered = label if re.match(rf"^\s*{index}\s*[.)]", label) else f"{index}. {label}"
    if critical and "critical" not in numbered.lower():
        return f"[CRITICAL CRITERIA] {numbered}"
    return numbered


def _section(ws: Worksheet, row: int, title: str, last_column: int) -> None:
    for column in range(1, last_column + 1):
        ws.cell(row, column).fill = _BLACK
    put_text(ws.cell(row, 1), title).font = _SECTION_FONT
    ws.cell(row, 1).alignment = _WRAP


def _label(ws: Worksheet, row: int, title: str, *, bold: bool = False) -> None:
    cell = put_text(ws.cell(row, 1), title)
    cell.fill = _CREAM
    cell.alignment = _WRAP
    cell.border = _BOX
    if bold:
        cell.font = _BOLD


def _yes_no_formatting(ws: Worksheet, cells: str, good: str, bad: str) -> None:
    ws.conditional_formatting.add(cells, CellIsRule(operator="equal", formula=[_quoted(good)], fill=_GREEN))
    ws.conditional_formatting.add(cells, CellIsRule(operator="equal", formula=[_quoted(bad)], fill=_RED))


def write_recording_sheet(
    ws: Worksheet, recording: MarkSheetRecording, *, levels_range: str
) -> list[StudentCells]:
    students = recording.students
    count = len(students)
    first_col, last_col = 2, 1 + max(count, 1)
    letters = [get_column_letter(first_col + i) for i in range(count)]
    content_rows = _union_rows(students, "content")
    comm_rows = _union_rows(students, "communication")

    ws.column_dimensions["A"].width = 73
    for letter in letters:
        ws.column_dimensions[letter].width = 32
    ws.freeze_panes = "B9"

    # Rows 1-3: the reviewers' rows, left for staff as on the reference sheet.
    for row, title in ((1, "Review 1"), (2, "Review 2"), (3, "PASS/FAIL after review")):
        _label(ws, row, title, bold=True)
        for column in range(first_col, last_col + 1):
            ws.cell(row, column).border = _BOX
            ws.cell(row, column).alignment = _WRAP
    info = (
        (4, "Student Sequence in the Session", lambda i, s: f"{i + 1} of {count}"),
        (5, "Student", lambda i, s: s.name),
        (6, "Clip", lambda i, s: s.clip_label),
        (7, "Assessed on", lambda i, s: _day(s.assessed_at)),
    )
    for row, title, value in info:
        _label(ws, row, title)
        for i, student in enumerate(students):
            cell = put_text(ws.cell(row, first_col + i), value(i, student))
            cell.fill = _CREAM
            cell.border = _BOX
            cell.alignment = _WRAP
            if row == 5:
                cell.font = _BOLD

    row = 8
    _section(ws, row, "Part 1 of 4: Analytical", last_col)
    content_first = row + 1
    content_row_of: dict[tuple[int, str], int] = {}
    for index, label, critical in content_rows:
        row += 1
        content_row_of[(index, label)] = row
        _label(ws, row, _criterion_title(index, label, critical), bold=critical)
    content_last = row
    part1_score_row = row + 1
    part1_result_row = row + 2
    summary_row = row + 3
    _label(ws, part1_score_row, "Score\n(Pass if ≥0.5 and all critical criteria must be met)", bold=True)
    _label(ws, part1_result_row, "Part 1 result", bold=True)
    _label(ws, summary_row, "Summary of the student's performance (AI marker)")
    row = summary_row + 1

    _section(ws, row, "Part 2 of 4: Communication & Professionalism", last_col)
    comm_first = row + 1
    comm_row_of: dict[tuple[int, str], int] = {}
    for index, label, _critical in comm_rows:
        row += 1
        comm_row_of[(index, label)] = row
        _label(ws, row, _criterion_title(index, label, False))
    comm_last = row
    part2_score_row = row + 1
    part2_result_row = row + 2
    comm_comment_row = row + 3
    final_row = row + 5
    overall_row = row + 6
    _label(ws, part2_score_row, "Score\n(Pass if the marks reach the rubric's pass mark)", bold=True)
    _label(ws, part2_result_row, "Part 2 result", bold=True)
    _label(ws, comm_comment_row, "Comments about the student's communication (AI marker)")
    _label(ws, final_row, "Final Score \n(Part 1 + Part 2)", bold=True)
    _label(ws, overall_row, "Overall result\n(Pass if both parts pass)", bold=True)

    row = overall_row + 1
    _section(ws, row, "Part 3 of 4: Feedback for Students", last_col)
    keep_row, start_row, stop_row = row + 1, row + 2, row + 3
    _label(ws, keep_row, "Areas student did well - Things to KEEP doing")
    _label(ws, start_row, "Areas student can improve on - Things to START doing")
    _label(ws, stop_row, "Areas student should prevent doing - Things to STOP doing")
    row = stop_row + 1
    _section(ws, row, "Part 4 of 4: Feedback for UC", last_col)
    comfortable_row, uc_comment_row = row + 1, row + 2
    _label(ws, comfortable_row, "Would you feel comfortable passing this student for this station? \n(Choose Yes or No)")
    _label(ws, uc_comment_row, "[Optional] Write here if you have any other thing that you would like UC or the OSCE team know.")

    cells: list[StudentCells] = []
    for i, student in enumerate(students):
        letter = letters[i]
        column = first_col + i
        content, comm = student.content, student.communication
        p1_score = p1_result = p2_score = p2_result = final = overall = None

        if content and content.criteria:
            critical_cells = []
            for criterion in content.criteria:
                target = content_row_of[(criterion.index, criterion.label)]
                put_text(ws.cell(target, column), criterion.mark)
                if criterion.critical:
                    critical_cells.append(f"{letter}{target}")
            rng = f"{letter}{content_first}:{letter}{content_last}"
            _formula(
                ws.cell(part1_score_row, column),
                f'IF(COUNTA({rng})=0,"",COUNTIF({rng},"Yes")/COUNTA({rng}))',
                "0.00",
            )
            conditions = [f"{letter}{part1_score_row}>=0.5", *(f'{ref}="Yes"' for ref in critical_cells)]
            _formula(
                ws.cell(part1_result_row, column),
                f'IF({letter}{part1_score_row}="","",IF(AND({",".join(conditions)}),"Pass","Fail"))',
            )
            p1_score, p1_result = part1_score_row, part1_result_row
        if content:
            put_text(ws.cell(summary_row, column), content.summary)
            put_text(ws.cell(keep_row, column), content.keep)
            put_text(ws.cell(start_row, column), content.start)
            put_text(ws.cell(stop_row, column), content.stop)

        if comm and comm.criteria:
            for criterion in comm.criteria:
                target = comm_row_of[(criterion.index, criterion.label)]
                put_text(ws.cell(target, column), _LEVEL_TEXT.get((criterion.mark or "").lower()))
            rng = f"{letter}{comm_first}:{letter}{comm_last}"
            points = "+".join(
                f"COUNTIF({rng},{_quoted(text)})*{_number(comm.scale[short])}" for short, text in COMMUNICATION_LEVELS
            )
            top = _number(max(comm.scale.values()))
            _formula(
                ws.cell(part2_score_row, column),
                f'IF(COUNTA({rng})=0,"",({points})/(COUNTA({rng})*{top}))',
                "0.00",
            )
            if comm.pass_threshold is not None:
                # The pass mark is in points; compared as the same division the
                # score is, so 11/21 meets 11/21 exactly.
                bar = f"{_number(comm.pass_threshold)}/(COUNTA({rng})*{top})"
            else:
                bar = "0.5"
            _formula(
                ws.cell(part2_result_row, column),
                f'IF({letter}{part2_score_row}="","",IF({letter}{part2_score_row}>={bar},"Pass","Fail"))',
            )
            p2_score, p2_result = part2_score_row, part2_result_row
        if comm:
            put_text(ws.cell(comm_comment_row, column), comm.summary)

        if p1_score and p2_score:
            _formula(
                ws.cell(final_row, column),
                f'IF(OR({letter}{p1_score}="",{letter}{p2_score}=""),"",{letter}{p1_score}*50+{letter}{p2_score}*50)',
                "0.0",
            )
            _formula(
                ws.cell(overall_row, column),
                f'IF(OR({letter}{p1_result}="",{letter}{p2_result}=""),"",'
                f'IF(AND({letter}{p1_result}="Pass",{letter}{p2_result}="Pass"),"Pass","Fail"))',
            )
            final, overall = final_row, overall_row

        for target in range(content_first, uc_comment_row + 1):
            cell = ws.cell(target, column)
            cell.border = _BOX
            if cell.alignment is None or not cell.alignment.wrap_text:
                cell.alignment = _WRAP
        for target in (part1_score_row, part1_result_row, part2_score_row, part2_result_row, final_row, overall_row):
            ws.cell(target, column).fill = _CREAM
            ws.cell(target, column).font = _BOLD

        cells.append(
            StudentCells(
                sheet=ws.title,
                column=letter,
                part1_score=p1_score,
                part1_result=p1_result,
                part2_score=p2_score,
                part2_result=p2_result,
                final_score=final,
                overall_result=overall,
            )
        )

    if count:
        span = f"{letters[0]}{{0}}:{letters[-1]}{{1}}"
        if content_rows:
            content_cells = span.format(content_first, content_last)
            yes_no = DataValidation(type="list", formula1='"Yes,No"', allow_blank=True)
            yes_no.add(content_cells)
            ws.add_data_validation(yes_no)
            _yes_no_formatting(ws, content_cells, YES, NO)
        if comm_rows:
            levels = DataValidation(type="list", formula1=levels_range, allow_blank=True)
            levels.add(span.format(comm_first, comm_last))
            ws.add_data_validation(levels)
        comfortable = DataValidation(type="list", formula1='"Yes,No"', allow_blank=True)
        comfortable.add(span.format(comfortable_row, comfortable_row))
        ws.add_data_validation(comfortable)
        _yes_no_formatting(ws, span.format(comfortable_row, comfortable_row), YES, NO)
        for result_row in (1, 2, 3, part1_result_row, part2_result_row, overall_row):
            _yes_no_formatting(ws, span.format(result_row, result_row), PASS, FAIL)
    return cells


# ---------------------------------------------------------------- summary tab


_STATISTICS = (
    ("Students scored", "COUNT({r})", "0"),
    ("Mean", 'IFERROR(AVERAGE({r}),"")', None),
    ("Median", 'IFERROR(MEDIAN({r}),"")', None),
    ("Standard deviation", 'IFERROR(STDEV({r}),"")', None),
    ("Lowest", 'IF(COUNT({r})=0,"",MIN({r}))', None),
    ("Highest", 'IF(COUNT({r})=0,"",MAX({r}))', None),
)


def _ref(cells: StudentCells, row: int | None) -> str | None:
    return f"{quote_sheetname(cells.sheet)}!{cells.column}{row}" if row else None


def write_summary_sheet(
    ws: Worksheet,
    session_titles: Sequence[str],
    placed: Sequence[tuple[str, MarkSheetStudent, StudentCells]],
    generated_at: datetime,
) -> None:
    put_text(ws.cell(1, 1), "OSCE results summary").font = _TITLE_FONT
    put_text(
        ws.cell(2, 1),
        f"Generated {generated_at:%Y-%m-%d %H:%M} UTC · {len(session_titles)} sessions · {len(placed)} students",
    )
    put_text(
        ws.cell(3, 1),
        "Scores are the share of the marks available. Final score = Part 1 × 50 + Part 2 × 50, "
        "as on each session's sheet; every figure here follows that sheet, so a reviewed mark updates it.",
    ).alignment = Alignment(wrap_text=False)

    stats_title_row = 5
    stats_header_row = 6
    stats_first = 7
    pass_rows = (stats_first + len(_STATISTICS), stats_first + len(_STATISTICS) + 1, stats_first + len(_STATISTICS) + 2)
    sessions_title_row = pass_rows[-1] + 2
    sessions_header_row = sessions_title_row + 1
    sessions_first = sessions_header_row + 1
    students_title_row = sessions_first + len(session_titles) + 1
    student_header_row = students_title_row + 1
    first_student = student_header_row + 1
    last_student = first_student + max(len(placed), 1) - 1

    headers = ("No.", "Session", "Student", "Clip", "Part 1 score", "Part 1 result",
               "Part 2 score", "Part 2 result", "Final score", "Overall result")
    col = {name: get_column_letter(i + 1) for i, name in enumerate(headers)}

    def column_range(name: str) -> str:
        return f"${col[name]}${first_student}:${col[name]}${last_student}"

    # Overall statistics.
    put_text(ws.cell(stats_title_row, 1), "Overall statistics").font = _BOLD
    for i, title in enumerate(("Measure", "Part 1 (Analytical)", "Part 2 (Communication)", "Final score")):
        cell = put_text(ws.cell(stats_header_row, i + 1), title)
        cell.font = _BOLD
        cell.fill = _CREAM
        cell.border = _BOX
    measures = (("Part 1 score", "Part 1 result"), ("Part 2 score", "Part 2 result"), ("Final score", "Overall result"))
    for offset, (title, template, number_format) in enumerate(_STATISTICS):
        row = stats_first + offset
        put_text(ws.cell(row, 1), title).border = _BOX
        for i, (score, _result) in enumerate(measures):
            fmt = number_format or ("0.0" if score == "Final score" else "0.00")
            _formula(ws.cell(row, i + 2), template.format(r=column_range(score)), fmt).border = _BOX
    for row, (title, template, fmt) in zip(
        pass_rows,
        (
            ("Passed", 'COUNTIF({r},"Pass")', "0"),
            ("Failed", 'COUNTIF({r},"Fail")', "0"),
            ("Pass rate", 'IFERROR(COUNTIF({r},"Pass")/(COUNTIF({r},"Pass")+COUNTIF({r},"Fail")),"")', "0%"),
        ),
        strict=True,
    ):
        put_text(ws.cell(row, 1), title).border = _BOX
        for i, (_score, result) in enumerate(measures):
            _formula(ws.cell(row, i + 2), template.format(r=column_range(result)), fmt).border = _BOX

    # By session.
    put_text(ws.cell(sessions_title_row, 1), "By session").font = _BOLD
    session_headers = ("Session", "Students", "Mean final score", "Lowest", "Highest", "Passed", "Pass rate")
    for i, title in enumerate(session_headers):
        cell = put_text(ws.cell(sessions_header_row, i + 1), title)
        cell.font = _BOLD
        cell.fill = _CREAM
        cell.border = _BOX
    session_col = column_range("Session")
    final_col = column_range("Final score")
    overall_col = column_range("Overall result")
    for offset, title in enumerate(session_titles):
        row = sessions_first + offset
        put_text(ws.cell(row, 1), title).border = _BOX
        key = f"$A{row}"
        formulas = (
            (f"COUNTIF({session_col},{key})", "0"),
            (f'IFERROR(AVERAGEIF({session_col},{key},{final_col}),"")', "0.0"),
            (f'IF(COUNTIFS({session_col},{key},{final_col},">=0")=0,"",_xlfn.MINIFS({final_col},{session_col},{key}))', "0.0"),
            (f'IF(COUNTIFS({session_col},{key},{final_col},">=0")=0,"",_xlfn.MAXIFS({final_col},{session_col},{key}))', "0.0"),
            (f'COUNTIFS({session_col},{key},{overall_col},"Pass")', "0"),
            (
                f'IFERROR(COUNTIFS({session_col},{key},{overall_col},"Pass")/'
                f'(COUNTIFS({session_col},{key},{overall_col},"Pass")+COUNTIFS({session_col},{key},{overall_col},"Fail")),"")',
                "0%",
            ),
        )
        for i, (expression, fmt) in enumerate(formulas):
            _formula(ws.cell(row, i + 2), expression, fmt).border = _BOX

    # Every student.
    put_text(ws.cell(students_title_row, 1), "Students").font = _BOLD
    for i, title in enumerate(headers):
        cell = put_text(ws.cell(student_header_row, i + 1), title)
        cell.font = _BOLD
        cell.fill = _CREAM
        cell.border = _BOX
    for offset, (sheet, student, cells) in enumerate(placed):
        row = first_student + offset
        ws.cell(row, 1).value = offset + 1
        put_text(ws.cell(row, 2), sheet)
        put_text(ws.cell(row, 3), student.name)
        put_text(ws.cell(row, 4), student.clip_label)
        for name, source, fmt in (
            ("Part 1 score", cells.part1_score, "0.00"),
            ("Part 1 result", cells.part1_result, None),
            ("Part 2 score", cells.part2_score, "0.00"),
            ("Part 2 result", cells.part2_result, None),
            ("Final score", cells.final_score, "0.0"),
            ("Overall result", cells.overall_result, None),
        ):
            reference = _ref(cells, source)
            target = ws[f"{col[name]}{row}"]
            if reference:
                _formula(target, reference, fmt)
        for column in range(1, len(headers) + 1):
            ws.cell(row, column).border = _BOX
    if placed:
        for name in ("Part 1 result", "Part 2 result", "Overall result"):
            _yes_no_formatting(ws, f"{col[name]}{first_student}:{col[name]}{last_student}", PASS, FAIL)

    for letter, width in zip("ABCDEFGHIJ", (24, 30, 30, 18, 14, 14, 14, 14, 13, 15), strict=True):
        ws.column_dimensions[letter].width = width
    ws.freeze_panes = None


# ------------------------------------------------------------------- workbook


def build_workbook(recordings: Sequence[MarkSheetRecording], generated_at: datetime) -> Workbook:
    """One tab per recording; a ``Summary`` tab first when there is more than one."""
    workbook = Workbook()
    with_summary = len(recordings) > 1
    taken = {_LISTS_SHEET_TITLE.casefold()}
    if with_summary:
        taken.add(SUMMARY_SHEET_TITLE.casefold())
        summary = workbook.active
        summary.title = SUMMARY_SHEET_TITLE
    else:
        workbook.remove(workbook.active)

    # The communication dropdown's four phrases are longer together than the
    # 255 characters a literal list may hold, so they live on a hidden sheet.
    lists = workbook.create_sheet(_LISTS_SHEET_TITLE)
    for i, (_short, text) in enumerate(COMMUNICATION_LEVELS, start=1):
        put_text(lists.cell(i, 1), text)
    lists.sheet_state = "hidden"
    levels_range = f"{quote_sheetname(_LISTS_SHEET_TITLE)}!$A$1:$A${len(COMMUNICATION_LEVELS)}"

    placed: list[tuple[str, MarkSheetStudent, StudentCells]] = []
    titles: list[str] = []
    for number, recording in enumerate(recordings, start=1):
        title = sheet_title(recording.name, taken, f"Session {number}")
        titles.append(title)
        ws = workbook.create_sheet(title)
        for student, cells in zip(recording.students, write_recording_sheet(ws, recording, levels_range=levels_range), strict=True):
            placed.append((title, student, cells))

    # The hidden list sheet goes last, so the first visible tab is the one that opens.
    workbook.move_sheet(lists, offset=len(workbook.sheetnames) - 1 - workbook.sheetnames.index(_LISTS_SHEET_TITLE))
    if with_summary:
        write_summary_sheet(summary, titles, placed, generated_at)
    workbook.active = 0
    return workbook


def workbook_bytes(recordings: Sequence[MarkSheetRecording], generated_at: datetime) -> bytes:
    buffer = io.BytesIO()
    build_workbook(recordings, generated_at).save(buffer)
    return buffer.getvalue()
