"""The examiners' mark sheet as data: who goes on which tab, in what order, and
what each student's marks come to.

The Excel export reproduces the paper mark sheet examiners already use: students
are columns, criteria are rows, one tab per session. This module decides
everything about that workbook that is not drawing, and stays pure;
``app.services.mark_sheet_workbook`` turns a :class:`MarkSheet` into cells.

**Tabs.** A recording with clips is one tab. Single-student uploads are grouped
by topic, so thirty uploads of one case are thirty columns rather than thirty
tabs. The rows of a tab are one set of criteria, so students of one recording
(or topic) marked against different criteria, points or pass mark get a tab per
set. A student missing one of the two results joins the tab their other result
matches.

**Students are numbers.** The sheet carries no names or ids. A clip's number is
its position among the recording's student clips, so it agrees with the
"Student 5" the app shows even when student 4 was never assessed, and does not
move when a filter narrows the export.

**A missing mark is missing.** A part with any criterion unmarked has no score,
and the student's verdict is ``INCOMPLETE``; nothing is ever counted as 0.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.domain.communication_rubric import (
    SCORE_LABELS,
    RubricValidationError,
    default_pass_threshold,
    normalize_scoring_scale,
)
from app.domain.enums import ClipKind
from app.domain.results_export import CriterionExportRow, ScoredResultType

PART_WEIGHT = 50
PART_PASS_SHARE = 0.5

_CRITICAL_MARKER = re.compile(r"\[\s*critical criteria\s*\]\s*", re.IGNORECASE)
# "2024-PHR1012-OSCE-Case-12-Constipation.pdf" names the topic after its case number.
_CASE_NUMBER = re.compile(r"(?<![a-z])case[\s_-]*\d+[\s_-]+(?=\S)", re.IGNORECASE)
_LABEL_BY_KEY = {label.casefold(): label for label in SCORE_LABELS}


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCOMPLETE = "INCOMPLETE"


@dataclass(frozen=True, slots=True)
class ContentCriterion:
    label: str
    is_critical: bool


@dataclass(frozen=True, slots=True)
class CommunicationRubric:
    """The communication rows of a tab and what their answers are worth."""

    criteria: tuple[str, ...]
    points: tuple[int, ...]  # in SCORE_LABELS order
    pass_mark: float  # in points

    @property
    def full_marks(self) -> int:
        return max(self.points) * len(self.criteria)

    @property
    def pass_share(self) -> tuple[float, float]:
        """The pass mark as ``(numerator, denominator)`` of full marks.

        Totals are whole points, so a mark of 11 out of 21 *is* "at least half"
        and reads as the sheet's own "≥0.5" rule.
        """
        if self.pass_mark == (self.full_marks + 1) // 2:
            return (1, 2)
        return (self.pass_mark, self.full_marks)


@dataclass(frozen=True, slots=True)
class SheetStudent:
    number: int
    session_name: str
    content: tuple[bool | None, ...] = ()  # empty: no content result
    communication: tuple[str | None, ...] = ()  # SCORE_LABELS; empty: no result
    communication_comment: str = ""
    keep: str = ""
    start: str = ""
    stop: str = ""


@dataclass(frozen=True, slots=True)
class SheetTab:
    title: str
    topic: str
    session_size: int
    content: tuple[ContentCriterion, ...]
    communication: CommunicationRubric | None
    students: tuple[SheetStudent, ...]


@dataclass(frozen=True, slots=True)
class SheetSession:
    """One line of the statistics: a recording, or a topic's uploads. More than
    one tab only when its students were marked against different rubrics."""

    title: str
    topic: str
    tabs: tuple[SheetTab, ...]


@dataclass(frozen=True, slots=True)
class MarkSheet:
    sessions: tuple[SheetSession, ...]
    has_summary: bool


@dataclass(frozen=True, slots=True)
class StudentMarks:
    """What the sheet's formulas come to; ``None`` where the cell is blank."""

    analytical: float | None
    communication: float | None
    final: float | None
    critical_missed: int | None
    analytical_result: Verdict | None  # PASS or FAIL
    communication_result: Verdict | None
    verdict: Verdict


@dataclass(frozen=True, slots=True)
class ScoredStudentInfo:
    """What a scored session's mark sheet needs beyond its criterion rows."""

    session_id: str
    root_session_id: str
    is_clip: bool
    clip_id: str | None
    case_study_file_name: str | None
    scoring_scale: Any = None
    pass_threshold: Any = None
    communication_comment: str = ""
    keep_start_stop: Mapping[str, Any] = field(default_factory=dict)


def grade(tab: SheetTab, student: SheetStudent) -> StudentMarks:
    """The student's marks, by the same rules the workbook's formulas spell.

    The workbook stores these beside the formulas, because a viewer that never
    recalculates (Excel's Protected View, a mail preview) shows stored values.
    """
    analytical = critical_missed = communication = None
    analytical_result = communication_result = None
    if student.content and None not in student.content:
        analytical = sum(map(bool, student.content)) / len(student.content)
        critical_missed = sum(
            1 for met, criterion in zip(student.content, tab.content, strict=True) if criterion.is_critical and not met
        )
        analytical_result = _pass_or_fail(analytical >= PART_PASS_SHARE and not critical_missed)
    rubric = tab.communication
    if rubric and student.communication and None not in student.communication:
        points = dict(zip(SCORE_LABELS, rubric.points, strict=True))
        communication = sum(points[str(label)] for label in student.communication) / rubric.full_marks
        needed, out_of = rubric.pass_share
        communication_result = _pass_or_fail(communication >= needed / out_of)
    if analytical is None or communication is None:
        final, verdict = None, Verdict.INCOMPLETE
    else:
        final = analytical * PART_WEIGHT + communication * PART_WEIGHT
        verdict = _pass_or_fail(Verdict.FAIL not in (analytical_result, communication_result))
    return StudentMarks(
        analytical, communication, final, critical_missed, analytical_result, communication_result, verdict
    )


def _pass_or_fail(passed: bool) -> Verdict:
    return Verdict.PASS if passed else Verdict.FAIL


def topic_of(case_study_file_name: str | None) -> str:
    """The case a session was marked against, read from its PDF's file name."""
    stem = re.sub(r"\.pdf$", "", (case_study_file_name or "").strip(), flags=re.IGNORECASE)
    match = _CASE_NUMBER.search(stem)
    return " ".join(re.split(r"[\s_-]+", stem[match.end() :] if match else stem)).strip()


def student_numbers(clips: Sequence[Any], scored_clip_ids: Sequence[str | None]) -> tuple[list[int], int]:
    """Each scored clip's student number, and how many students the session has.

    ``clips`` is the recording's clip list in timeline order. A scored clip the
    list does not hold (the recording lost its list, or the child names no clip)
    is numbered after the ones it does, in the order given. A clip an earlier
    split left behind is not among the scored ones.
    """
    student_clips = [
        str(clip.get("id")) for clip in clips if isinstance(clip, dict) and clip.get("kind") != ClipKind.INTERMISSION
    ]
    free = {clip_id: number for number, clip_id in enumerate(student_clips, start=1)}
    size = len(student_clips)
    numbers = []
    for clip_id in scored_clip_ids:
        number = free.pop(str(clip_id), None)
        if number is None:
            size += 1
            number = size
        numbers.append(number)
    return numbers, size


@dataclass(slots=True)
class _Scored:
    """One scored session while its tab is being worked out."""

    info: ScoredStudentInfo
    session_name: str
    topic: str
    content: tuple[ContentCriterion, ...] = ()
    content_marks: tuple[bool | None, ...] = ()
    communication: CommunicationRubric | None = None
    communication_marks: tuple[str | None, ...] = ()
    number: int = 1


def _communication_rubric(criteria: tuple[str, ...], info: ScoredStudentInfo) -> CommunicationRubric:
    try:
        scale = normalize_scoring_scale(info.scoring_scale)
    except RubricValidationError:
        # As the scorer reads a sheet with no usable scale.
        scale = normalize_scoring_scale(None)
    threshold = info.pass_threshold
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        threshold = default_pass_threshold(len(criteria), scale)
    return CommunicationRubric(criteria, tuple(scale[label] for label in SCORE_LABELS), threshold)


def _read_scored(rows: Iterable[CriterionExportRow], infos: Mapping[str, ScoredStudentInfo]) -> list[_Scored]:
    by_session: dict[str, dict[str, list[CriterionExportRow]]] = {}
    for row in rows:
        marked = by_session.setdefault(row.session_id, {}).setdefault(row.result_type, [])
        marked.append(row)
    scored = []
    for session_id, results in by_session.items():
        info = infos[session_id]
        first = next(iter(results.values()))[0]
        item = _Scored(info, first.root_session_name or first.root_session_id, topic_of(info.case_study_file_name))
        content = [row for row in results.get(ScoredResultType.CONTENT, []) if row.criterion_index is not None]
        item.content = tuple(
            ContentCriterion(_CRITICAL_MARKER.sub("", row.criterion_label or "").strip(), bool(row.is_critical))
            for row in content
        )
        item.content_marks = tuple(row.passed for row in content)
        spoken = [row for row in results.get(ScoredResultType.COMMUNICATION, []) if row.criterion_index is not None]
        if spoken:
            item.communication = _communication_rubric(tuple(row.criterion_label or "" for row in spoken), info)
            item.communication_marks = tuple(
                _LABEL_BY_KEY.get((row.score_label or "").strip().casefold()) for row in spoken
            )
        scored.append(item)
    return scored


def _rubric_sets(members: Sequence[_Scored]) -> list[list[_Scored]]:
    """Members split by the criteria they were marked against, in order of first
    appearance. Those with both results define the sets; one with a single
    result joins the first set that matches it."""
    sets: list[tuple[tuple[ContentCriterion, ...], CommunicationRubric | None, list[_Scored]]] = []
    for item in sorted(members, key=lambda member: not (member.content and member.communication)):
        for content, communication, group in sets:
            if (not item.content or item.content == content) and (
                item.communication is None or item.communication == communication
            ):
                group.append(item)
                break
        else:
            sets.append((item.content, item.communication, [item]))
    return sorted(
        (sorted(group, key=lambda member: member.number) for _, _, group in sets), key=lambda group: group[0].number
    )


def _session(title: str, members: Sequence[_Scored], size: int) -> SheetSession:
    topic = next((item.topic for item in members if item.topic), "")
    tabs = []
    for group in _rubric_sets(members):
        tabs.append(
            SheetTab(
                title=title,
                topic=topic,
                session_size=size,
                content=next((item.content for item in group if item.content), ()),
                communication=next((item.communication for item in group if item.communication), None),
                students=tuple(_student(item) for item in group),
            )
        )
    return SheetSession(title, topic, tuple(tabs))


def _student(item: _Scored) -> SheetStudent:
    feedback = item.info.keep_start_stop
    return SheetStudent(
        number=item.number,
        session_name=item.session_name,
        content=item.content_marks,
        communication=item.communication_marks,
        communication_comment=item.info.communication_comment,
        keep=str(feedback.get("keep") or ""),
        start=str(feedback.get("start") or ""),
        stop=str(feedback.get("stop") or ""),
    )


def build_mark_sheet(
    rows: Iterable[CriterionExportRow],
    infos: Mapping[str, ScoredStudentInfo],
    clips_by_recording: Mapping[str, Sequence[Any]],
) -> MarkSheet:
    """The workbook for these criterion rows (in export order, so recordings
    and topics appear in the order the exam was recorded)."""
    scored = _read_scored(rows, infos)
    recordings: dict[tuple[bool, str], list[_Scored]] = {}
    for item in scored:
        key = item.info.root_session_id if item.info.is_clip else item.topic.casefold()
        recordings.setdefault((item.info.is_clip, key), []).append(item)

    sessions = []
    for (is_clip, key), members in recordings.items():
        if is_clip:
            numbers, size = student_numbers(
                clips_by_recording.get(key, ()), [member.info.clip_id for member in members]
            )
            title = members[0].session_name
        else:
            numbers, size = list(range(1, len(members) + 1)), len(members)
            title = members[0].session_name if size == 1 else members[0].topic or "Uploads with no case study"
        for member, number in zip(members, numbers, strict=True):
            member.number = number
        sessions.append(_session(title, members, size))
    selected = {item.info.root_session_id for item in scored}
    has_summary = len(selected) > 1 or sum(len(session.tabs) for session in sessions) > 1
    return MarkSheet(tuple(sessions), has_summary)


def tab_names(titles: Iterable[str], *, reserved: Iterable[str] = ()) -> list[str]:
    """Titles as worksheet names Excel accepts: at most 31 characters, none of
    ``[]:*?/\\``, no apostrophe at either end, unique whatever their case."""
    used = {name.casefold() for name in reserved} | {"history"}  # "History" is Excel's own
    names = []
    for title in titles:
        base = re.sub(r"[\[\]:*?/\\\x00-\x1f]", "-", title).strip().strip("'").strip() or "Session"
        name, copy = base[:31].rstrip(" '"), 1
        while name.casefold() in used:
            copy += 1
            suffix = f" ({copy})"
            name = base[: 31 - len(suffix)].rstrip() + suffix
        used.add(name.casefold())
        names.append(name)
    return names
