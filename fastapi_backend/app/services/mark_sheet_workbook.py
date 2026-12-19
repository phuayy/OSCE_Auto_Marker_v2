"""Draws a :class:`~app.domain.mark_sheet.MarkSheet` as an Excel workbook.

The layout, wording and colours are the examiners' own sheet. Three things
differ from it on purpose:

* **The communication score is a native formula.** The original is a Google
  Sheets formula Excel can only freeze. Here it reads the points table under
  the tab, which is also the dropdown's source, so a rubric worth other points
  needs no other formula.
* **Every score, verdict and statistic is a live formula**, and each is stored
  with its value (:func:`app.domain.mark_sheet.grade`). A viewer that does not
  recalculate, Excel's Protected View among them, shows the stored value.
* **A part with an unmarked criterion has a blank score**, never a low one.

Text is always written as text (never ``write``, which would turn "=1+1" from a
rubric into a formula).
"""

from __future__ import annotations

import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from io import BytesIO
from typing import Any

import xlsxwriter
from xlsxwriter.utility import quote_sheetname, xl_col_to_name

from app.domain.communication_rubric import SCORE_LABELS
from app.domain.mark_sheet import (
    PART_PASS_SHARE,
    PART_WEIGHT,
    MarkSheet,
    SheetSession,
    SheetStudent,
    SheetTab,
    StudentMarks,
    Verdict,
    grade,
    tab_names,
)

SUMMARY_NAME = "Summary"
MAX_CELL_CHARS = 32_767

_LEVEL_TEXT = {
    "All": "ALL performance indicators CONSISTENTLY AT THE EXPECTED LEVEL",
    "Most": "MOST performance indicators CONSISTENTLY AT THE EXPECTED LEVEL",
    "Some": "ONLY SOME performance indicators CONSISTENTLY AT THE EXPECTED LEVEL",
    "None": "NONE of the performance indicators CONSISTENTLY AT THE EXPECTED LEVEL",
}

_BLACK, _WHITE, _CREAM, _GRID = "#000000", "#FFFFFF", "#FFF2CC", "#B7B7B7"
_GREEN, _RED, _BLUE, _PALE_BLUE = "#B7E1CD", "#F4CCCC", "#9FC5E8", "#CFE2F3"

Style = dict[str, Any]
_BOX: Style = {"border": 1, "border_color": _GRID, "valign": "top", "text_wrap": True}
_LABEL: Style = {**_BOX, "bg_color": _CREAM, "font_size": 10, "valign": "vcenter"}
_HINT_LABEL: Style = {**_LABEL, "align": "right"}
_BAR: Style = {"bg_color": _BLACK, "font_color": _WHITE, "bold": True, "font_size": 14, "valign": "vcenter", "text_wrap": True}
_SCORE: Style = {**_BOX, "bg_color": _CREAM, "bold": True, "font_size": 12, "align": "center", "valign": "vcenter", "num_format": "0.00"}
_HEADER: Style = {**_BOX, "bg_color": _BLACK, "font_color": _WHITE, "bold": True, "valign": "vcenter"}

_PLAIN: Style = {"font_size": 10}
_CRITICAL: Style = {"font_size": 10, "bold": True, "font_color": "#FF0000"}
_HEADLINE: Style = {"font_size": 11, "bold": True}
_RULE: Style = {"font_size": 9, "italic": True, "font_color": "#0000FF"}
_NOTE: Style = {"font_size": 10, "font_color": "#0000FF"}
_NOTE_TAG: Style = {**_NOTE, "bold": True}

Fragments = Sequence[tuple[str, Style]]


class _Canvas:
    """A worksheet plus the workbook's formats, addressed by (row, column)."""

    def __init__(self, workbook: xlsxwriter.Workbook, name: str, formats: dict[tuple, Any]) -> None:
        self._workbook, self._formats = workbook, formats
        self.name = name
        self.sheet = workbook.add_worksheet(name)

    def format(self, style: Style) -> Any:
        key = tuple(sorted({"font_name": "Arial", "font_size": 11, **style}.items()))
        if key not in self._formats:
            self._formats[key] = self._workbook.add_format(dict(key))
        return self._formats[key]

    def fill(self, color: str) -> Any:
        key = ("fill", color)
        if key not in self._formats:
            self._formats[key] = self._workbook.add_format({"bg_color": color})
        return self._formats[key]

    def text(self, row: int, column: int, value: str, style: Style) -> None:
        if not value:
            self.sheet.write_blank(row, column, None, self.format(style))
            return
        if value.startswith(("=", "+", "-", "@")):
            # Keeps it text when someone edits the cell, too.
            style = {**style, "quote_prefix": True}
        self.sheet.write_string(row, column, value[:MAX_CELL_CHARS], self.format(style))

    def rich(self, row: int, column: int, fragments: Fragments, style: Style) -> None:
        pieces = [piece for text, font in fragments for piece in (self.format(font), text)]
        self.sheet.write_rich_string(row, column, *pieces, self.format(style))

    def number(self, row: int, column: int, value: float, style: Style) -> None:
        self.sheet.write_number(row, column, value, self.format(style))

    def formula(self, row: int, column: int, formula: str, value: Any, style: Style) -> None:
        self.sheet.write_formula(row, column, f"={formula}", self.format(style), "" if value is None else value)


@dataclass(frozen=True, slots=True)
class _DrawnTab:
    """Where the Summary finds a tab's results."""

    name: str
    student_count: int
    analytical: int
    communication: int
    final: int
    missed: int
    verdict: int
    pass_mark: str  # of the communication part: a cell on the tab, or a number

    def cell(self, row: int, index: int) -> str:
        return f"{quote_sheetname(self.name)}!{xl_col_to_name(index + 1)}{row + 1}"

    def across(self, row: int) -> str:
        return f"{quote_sheetname(self.name)}!$B${row + 1}:${xl_col_to_name(self.student_count)}${row + 1}"


class _TabDrawer:
    """One session tab, drawn top to bottom."""

    def __init__(self, canvas: _Canvas, tab: SheetTab) -> None:
        self.canvas, self.tab = canvas, tab
        self.marks = [grade(tab, student) for student in tab.students]
        self.last = len(tab.students)
        self.row = 0
        self.critical_rows: list[int] = []

    # -- one row at a time

    def _cells(self, draw: Callable[[int, SheetStudent, StudentMarks], None]) -> None:
        for column, (student, marks) in enumerate(zip(self.tab.students, self.marks, strict=True), start=1):
            draw(column, student, marks)

    def _next(self, height: float | None = None) -> int:
        if height is not None:
            self.canvas.sheet.set_row(self.row, height)
        self.row += 1
        return self.row - 1

    def _label(self, label: str | Fragments, style: Style) -> None:
        if isinstance(label, str):
            self.canvas.text(self.row, 0, label, style)
        else:
            self.canvas.rich(self.row, 0, label, style)

    def _bar(self, text: str = "", height: float = 22.5) -> None:
        self.canvas.text(self.row, 0, text, _BAR)
        self._cells(lambda column, *_: self.canvas.text(self.row, column, "", _BAR))
        self._next(height)

    def _text_row(
        self,
        label: str | Fragments,
        read: Callable[[SheetStudent], str] = lambda _: "",
        *,
        style: Style = _HINT_LABEL,
        cell: Style | None = None,
        blank_height: float | None = None,
    ) -> int:
        """A row of text cells. ``blank_height`` gives examiners room to write;
        a row that already holds text is left for Excel to fit to it."""
        self._label(label, style)
        self._cells(lambda column, student, _: self.canvas.text(self.row, column, read(student), cell or {**_BOX, "font_size": 10}))
        return self._next(None if any(read(student) for student in self.tab.students) else blank_height)

    def _score_row(
        self,
        label: str | Fragments,
        formula: Callable[[str], str],
        read: Callable[[StudentMarks], Any],
        *,
        style: Style = _SCORE,
        label_style: Style | None = None,
        height: float | None = None,
    ) -> int:
        self._label(label, label_style or {**_HINT_LABEL, "font_size": 11, "bold": True})
        self._cells(
            lambda column, _, marks: self.canvas.formula(
                self.row, column, formula(xl_col_to_name(column)), read(marks), style
            )
        )
        return self._next(height)

    def _shade(self, first: int, last: int, condition: str, color: str) -> None:
        """Shade the student cells of some rows. ``{cell}`` is the cell judged."""
        self.canvas.sheet.conditional_format(
            first, 1, last, self.last,
            {"type": "formula", "criteria": "=" + condition.format(cell=f"B{first + 1}"), "format": self.canvas.fill(color)},
        )

    def _dropdown(self, first: int, last: int, source: list[str] | str) -> None:
        self.canvas.sheet.data_validation(first, 1, last, self.last, {"validate": "list", "source": source})

    # -- the sheet

    def draw(self) -> _DrawnTab:
        self._review_rows()
        self._bar("Part 1 of 4: Analytical")
        analytical = self._analytical()
        self._text_row(
            [("[Mandatory]", _NOTE_TAG), (" For quality assurance purposes, write down the student’s main answer or recommendation", _NOTE),
             (" VERBATIM", _NOTE_TAG), (" for this case whether correct or incorrect.", _NOTE)],
            blank_height=50.25,
        )
        self._bar("Part 2 of 4: Communication & Professionalism")
        communication, pass_cell = self._communication()
        self._filled_row(
            [("[Optional]", _NOTE_TAG), (" Please write here if you have any comments about the student's communication (ESPECIALLY if the "
              "student CONSISTENTLY does not demonstrate the performance indicator at the expected level)", _NOTE)],
            lambda student: student.communication_comment, blank_height=49.5,
        )
        self._bar(height=12)
        final, missed, verdict = self._results(analytical, communication, pass_cell)
        self._feedback()
        self.canvas.sheet.freeze_panes(4, 1)
        self.canvas.sheet.set_column(0, 0, 73)
        self.canvas.sheet.set_column(1, self.last, 31.38)
        pass_mark = f"{quote_sheetname(self.canvas.name)}!{pass_cell}" if self.tab.communication else pass_cell
        return _DrawnTab(self.canvas.name, self.last, analytical, communication, final, missed, verdict, pass_mark)

    def _review_rows(self) -> None:
        review = {**_BOX, "align": "right", "bold": True, "font_color": "#FF0000"}
        for label in ("Review 1", "Review 2"):
            self._text_row(label, style=review)
        row = self._text_row("PASS/FAIL after review", style=review)
        self._dropdown(row, row, [Verdict.PASS.value, Verdict.FAIL.value])
        self._text_row(
            "Student Sequence in the Session",
            lambda student: f"{student.number} of {self.tab.session_size}",
            style={**_HINT_LABEL, "font_size": 11},
            cell={**_BOX, "bg_color": _CREAM, "bold": True, "align": "left"},
        )

    def _analytical(self) -> int:
        first = self.row
        answer = {**_BOX, "align": "center", "valign": "vcenter", "rotation": 90}
        for index, criterion in enumerate(self.tab.content):
            number = f"{index + 1}. "
            self._text_row(
                [(number, _PLAIN), ("[CRITICAL CRITERIA]", _CRITICAL), (f" {criterion.label}", _PLAIN)]
                if criterion.is_critical
                else number + criterion.label,
                lambda student, index=index: _yes_no(student.content, index),
                style=_LABEL, cell=answer,
            )
        last = self.row - 1
        if self.tab.content:
            self._dropdown(first, last, ["Yes", "No"])
            self._shade(first, last, '{cell}="Yes"', _GREEN)
            self._shade(first, last, '{cell}="No"', _RED)

        def formula(column: str) -> str:
            if not self.tab.content:
                return '""'
            answers = f"{column}{first + 1}:{column}{last + 1}"
            return (
                f'IF(COUNTIF({answers},"Yes")+COUNTIF({answers},"No")<ROWS({answers}),"",'
                f'COUNTIF({answers},"Yes")/ROWS({answers}))'
            )

        row = self._score_row(
            [("Score\n", _HEADLINE), ("(Pass if  ≥0.5 and all critical criteria must be met)", _RULE)],
            formula, lambda marks: marks.analytical,
        )
        self._shade_by_pass_mark(row, str(PART_PASS_SHARE))
        self.critical_rows = [first + index for index, criterion in enumerate(self.tab.content) if criterion.is_critical]
        return row

    def _communication(self) -> tuple[int, str]:
        """The communication rows and score; returns the score's row and the
        cell holding the pass mark."""
        rubric = self.tab.communication
        first = self.row
        answer = {**_BOX, "align": "center", "valign": "vcenter"}
        for index, label in enumerate(rubric.criteria if rubric else ()):
            self._text_row(
                f"{index + 1}. {label}",
                lambda student, index=index: _level(student.communication, index),
                style=_LABEL, cell=answer,
            )
        last = self.row - 1
        if rubric is None:
            row = self._score_row([("Score\n", _HEADLINE), ("(No communication result)", _RULE)], lambda _: '""', lambda _: None)
            return row, str(PART_PASS_SHARE)

        # The points table sits under the sheet: everything from here on has a
        # fixed number of rows (score, comment, bar, three results, feedback).
        table = last + _ROWS_BETWEEN_LEVELS_AND_POINTS
        labels = f"$A${table + 2}:$A${table + 1 + len(SCORE_LABELS)}"
        points = f"$B${table + 2}:$B${table + 1 + len(SCORE_LABELS)}"
        pass_row = table + 1 + len(SCORE_LABELS)
        pass_cell = f"$B${pass_row + 1}"
        small = {**_BOX, "font_size": 10}
        self.canvas.text(table, 0, "Communication scale (the dropdown and the score read this table)", {"bold": True, "font_size": 10})
        self.canvas.text(table, 1, "Points", {"bold": True, "font_size": 10})
        for offset, (level, value) in enumerate(zip(SCORE_LABELS, rubric.points, strict=True), start=1):
            self.canvas.text(table + offset, 0, _LEVEL_TEXT[level], small)
            self.canvas.number(table + offset, 1, value, small)
        needed, out_of = rubric.pass_share
        self.canvas.text(pass_row, 0, "Pass mark (share of full marks)", small)
        self.canvas.formula(pass_row, 1, f"{needed:g}/{out_of:g}", needed / out_of, {**small, "num_format": "0.00"})

        self._dropdown(first, last, f"={labels}")
        self._shade(first, last, "LEN(TRIM({cell}))>0", _PALE_BLUE)

        def formula(column: str) -> str:
            answers = f"{column}{first + 1}:{column}{last + 1}"
            return (
                f'IF(SUMPRODUCT(COUNTIF({answers},{labels}))<ROWS({answers}),"",'
                f"SUMPRODUCT(COUNTIF({answers},{labels}),{points})/(MAX({points})*ROWS({answers})))"
            )

        rule = "(Pass if  ≥0.5)" if (needed, out_of) == (1, 2) else f"(Pass if at least {needed:g} of {out_of:g} points)"
        row = self._score_row([("Score\n", _HEADLINE), (rule, _RULE)], formula, lambda marks: marks.communication)
        self._shade_by_pass_mark(row, pass_cell)
        return row, pass_cell

    def _results(self, analytical: int, communication: int, pass_cell: str) -> tuple[int, int, int]:
        part_1, part_2 = f"{analytical + 1}", f"{communication + 1}"
        final = self._score_row(
            "Final Score \n(Part 1 + Part 2)",
            lambda c: f'IF(COUNT({c}{part_1},{c}{part_2})<2,"",{c}{part_1}*{PART_WEIGHT}+{c}{part_2}*{PART_WEIGHT})',
            lambda marks: marks.final, label_style={**_BAR, "align": "right"}, height=48.75,
        )
        self._shade_by_pass_mark(final, str(PART_WEIGHT))
        missed = self._score_row(
            "Critical criteria missed",
            # Starts from 0 so a lone (cell="No") is a number: Excel's FALSE is not equal to 0.
            lambda c: f'IF({c}{part_1}="","",0' + "".join(f'+({c}{row + 1}="No")' for row in self.critical_rows) + ")",
            lambda marks: marks.critical_missed, style={**_SCORE, "num_format": "0"},
        )
        self._shade(missed, missed, "AND(ISNUMBER({cell}),{cell}>0)", _RED)
        verdict = self._score_row(
            [("Result\n", _HEADLINE), ("(Pass if both parts pass and no critical criterion is missed)", _RULE)],
            lambda c: (
                f'IF({c}{final + 1}="","{Verdict.INCOMPLETE}",IF(AND({c}{part_1}>={PART_PASS_SHARE},{c}{part_2}>={pass_cell},'
                f'{c}{missed + 1}=0),"{Verdict.PASS}","{Verdict.FAIL}"))'
            ),
            lambda marks: marks.verdict.value,
        )
        self._shade(verdict, verdict, f'{{cell}}="{Verdict.FAIL}"', _RED)
        self._shade(verdict, verdict, f'{{cell}}="{Verdict.PASS}"', _BLUE)
        return final, missed, verdict

    def _feedback(self) -> None:
        self._bar("Part 3 of 4: Feedback for Students\n(Provide at least three pieces of feedback to help the student improve)", 60)
        for lead, word, color, read in (
            ("Areas student did well - Things to ", "KEEP", "#00FF00", lambda student: student.keep),
            ("Areas student can improve on - Things to ", "START", "#FF9900", lambda student: student.start),
            ("Areas student should prevent doing - Things to ", "STOP", "#FF0000", lambda student: student.stop),
        ):
            self._filled_row(
                [(lead, _PLAIN), (word, {**_PLAIN, "bold": True, "font_color": color}), (" doing", _PLAIN)],
                read, style=_LABEL, blank_height=56.25,
            )
        self._text_row(
            [("[Optional]", _NOTE_TAG), (" Write here to provide any additional KEEP–START–STOP feedback.", _NOTE)], blank_height=56.25
        )
        self._bar("Part 4 of 4: Feedback for UC", 26.25)
        row = self._text_row(
            "Would you feel comfortable passing this student for this station? \n(Choose Yes or No)",
            style=_LABEL, cell={**_BOX, "bold": True, "align": "center"}, blank_height=43.5,
        )
        self._dropdown(row, row, ["Yes", "No"])
        self._text_row(
            [("[Optional]", _NOTE_TAG), (" Write here if you have any other thing that you would like UC or the OSCE team know.", _NOTE)],
            blank_height=43.5,
        )
        self._bar(height=7.5)

    def _filled_row(
        self, label: Fragments, read: Callable[[SheetStudent], str], *, style: Style = _HINT_LABEL, blank_height: float
    ) -> None:
        row = self._text_row(label, read, style=style, blank_height=blank_height)
        self._shade(row, row, "LEN(TRIM({cell}))>0", _PALE_BLUE)

    def _shade_by_pass_mark(self, row: int, mark: str) -> None:
        # ISNUMBER first: Excel ranks the text "" above every number.
        self._shade(row, row, f"AND(ISNUMBER({{cell}}),{{cell}}<{mark})", _RED)
        self._shade(row, row, f"AND(ISNUMBER({{cell}}),{{cell}}>={mark})", _BLUE)


# From the last communication criterion to the points table's heading: score,
# comment, bar, final, missed, verdict, the nine rows of parts 3 and 4, a gap.
_ROWS_BETWEEN_LEVELS_AND_POINTS = 17


def _yes_no(marks: Sequence[bool | None], index: int) -> str:
    met = marks[index] if marks else None
    return "" if met is None else "Yes" if met else "No"


def _level(marks: Sequence[str | None], index: int) -> str:
    level = marks[index] if marks else None
    return _LEVEL_TEXT[level] if level else ""


def _draw_summary(canvas: _Canvas, drawn: Sequence[tuple[SheetSession, list[_DrawnTab]]]) -> None:
    sheet = canvas.sheet
    canvas.text(0, 0, SUMMARY_NAME, {"bold": True, "font_size": 14})
    _header(canvas, 2, ("Session", "Topic", "Student", "Analytical", "Communication", "Final score (out of 100)",
                        "Critical criteria missed", "Pass/fail", "Analytical pass/fail", "Communication pass/fail"))
    text, score = _BOX, {**_BOX, "align": "center", "num_format": "0.00"}
    whole = {**score, "num_format": "0"}
    first = row = 3
    graded: list[tuple[SheetSession, list[_DrawnTab], list[StudentMarks]]] = []
    for session, places in drawn:
        session_marks = []
        for tab, place in zip(session.tabs, places, strict=True):
            for index, student in enumerate(tab.students):
                marks = grade(tab, student)
                session_marks.append(marks)
                canvas.text(row, 0, student.session_name, text)
                canvas.text(row, 1, tab.topic, text)
                canvas.number(row, 2, student.number, whole)
                for column, source, value, style in (
                    (3, place.analytical, marks.analytical, score),
                    (4, place.communication, marks.communication, score),
                    (5, place.final, marks.final, score),
                    (6, place.missed, marks.critical_missed, whole),
                    (7, place.verdict, marks.verdict.value, whole),
                ):
                    canvas.formula(row, column, place.cell(source, index), value, style)
                here = row + 1
                for column, part, condition, result in (
                    (8, "D", f"AND(D{here}>={PART_PASS_SHARE},G{here}=0)", marks.analytical_result),
                    (9, "E", f"E{here}>={place.pass_mark}", marks.communication_result),
                ):
                    canvas.formula(
                        row, column, f'IF({part}{here}="","",IF({condition},"{Verdict.PASS}","{Verdict.FAIL}"))', result, whole
                    )
                row += 1
        graded.append((session, places, session_marks))
    last = row - 1
    for column, condition, color in (
        ("G", "AND(ISNUMBER(G4),G4>0)", _RED),
        *((column, f'{column}4="{result}"', color) for column in "HIJ" for result, color in ((Verdict.FAIL, _RED), (Verdict.PASS, _BLUE))),
    ):
        sheet.conditional_format(
            f"{column}{first + 1}:{column}{last + 1}", {"type": "formula", "criteria": f"={condition}", "format": canvas.fill(color)}
        )

    def students(column: str) -> list[str]:
        return [f"${column}${first + 1}:${column}${last + 1}"]

    row += 1
    canvas.text(row, 0, "Statistics (final score out of 100)", {"bold": True, "font_size": 12})
    row += 1
    _header(canvas, row, ("Session", "Topic", *_STATISTICS, "Students missing a critical criterion"))
    for session, places, marks in graded:
        row += 1
        _statistics_row(
            canvas, row, session.title, session.topic, [(item.final, item.verdict) for item in marks],
            scores=[place.across(place.final) for place in places],
            results=[place.across(place.verdict) for place in places],
        )
        _critical_count(canvas, row, marks, [place.across(place.missed) for place in places])
    # From the student rows above, never from the session lines.
    everyone = [item for *_, marks in graded for item in marks]
    row += 1
    _statistics_row(
        canvas, row, "All students", "", [(item.final, item.verdict) for item in everyone],
        scores=students("F"), results=students("H"), emphasis=_EMPHASIS,
    )
    _critical_count(canvas, row, everyone, students("G"), emphasis=_EMPHASIS)

    row += 2
    canvas.text(row, 0, "Statistics by part, all students (share of full marks)", {"bold": True, "font_size": 12})
    _header(canvas, row + 1, ("Part", "", *_STATISTICS))
    _statistics_row(
        canvas, row + 2, "Analytical", "", [(item.analytical, item.analytical_result) for item in everyone],
        scores=students("D"), results=students("I"),
    )
    _statistics_row(
        canvas, row + 3, "Communication", "", [(item.communication, item.communication_result) for item in everyone],
        scores=students("E"), results=students("J"),
    )
    sheet.freeze_panes(3, 3)
    sheet.set_column(0, 1, 34)
    sheet.set_column(2, 2, 10)
    sheet.set_column(3, 9, 17)


def _header(canvas: _Canvas, row: int, titles: Sequence[str]) -> None:
    for column, title in enumerate(titles):
        canvas.text(row, column, title, _HEADER)


_STATISTICS = ("n", "Mean", "SD (sample)", "Median", "Min", "Max", "Pass rate")
_EMPHASIS: Style = {"bold": True}


def _count_if(ranges: list[str], condition: str) -> str:
    return "+".join(f'COUNTIF({item},"{condition}")' for item in ranges)


def _statistics_row(
    canvas: _Canvas, row: int, title: str, topic: str, marks: Sequence[tuple[float | None, Verdict | None]],
    *, scores: list[str], results: list[str], emphasis: Style | None = None,
) -> None:
    """One line of statistics over the given ranges. ``marks`` is the score and
    result in each of their cells; a student with no score is in no figure."""
    text = {**_BOX, **(emphasis or {})}
    score = {**text, "align": "center", "num_format": "0.00"}
    known = [value for value, _ in marks if value is not None]
    everyone, count = ",".join(scores), f"$C{row + 1}"

    canvas.text(row, 0, title, text)
    canvas.text(row, 1, topic, text)
    canvas.formula(row, 2, f"COUNT({everyone})", len(known), {**score, "num_format": "0"})
    for column, function, needed, calculate in (
        (3, "AVERAGE", 1, statistics.fmean),
        (4, "STDEV", 2, statistics.stdev),
        (5, "MEDIAN", 1, statistics.median),
        (6, "MIN", 1, min),
        (7, "MAX", 1, max),
    ):
        canvas.formula(
            row, column, f'IF({count}<{needed},"",{function}({everyone}))',
            calculate(known) if len(known) >= needed else None, score,
        )
    passed = sum(1 for _, result in marks if result is Verdict.PASS)
    canvas.formula(
        row, 8, f'IF({count}=0,"",({_count_if(results, Verdict.PASS)})/{count})',
        passed / len(known) if known else None, {**score, "num_format": "0.0%"},
    )


def _critical_count(
    canvas: _Canvas, row: int, marks: Sequence[StudentMarks], missed: list[str], *, emphasis: Style | None = None
) -> None:
    """Students who missed a critical criterion, the incomplete ones included:
    it needs only their analytical marks."""
    canvas.formula(
        row, 9, _count_if(missed, ">0"), sum(1 for item in marks if item.critical_missed),
        {**_BOX, "align": "center", "num_format": "0", **(emphasis or {})},
    )


def render_workbook(mark_sheet: MarkSheet) -> bytes:
    """The ``.xlsx`` file for a mark sheet."""
    buffer = BytesIO()
    workbook = xlsxwriter.Workbook(buffer, {"in_memory": True})
    formats: dict[tuple, Any] = {}
    names = iter(
        tab_names((tab.title for session in mark_sheet.sessions for tab in session.tabs), reserved=[SUMMARY_NAME])
    )
    summary = _Canvas(workbook, SUMMARY_NAME, formats) if mark_sheet.has_summary else None
    drawn = [
        (session, [_TabDrawer(_Canvas(workbook, next(names), formats), tab).draw() for tab in session.tabs])
        for session in mark_sheet.sessions
    ]
    if summary is not None:
        _draw_summary(summary, drawn)
    workbook.close()
    return buffer.getvalue()
