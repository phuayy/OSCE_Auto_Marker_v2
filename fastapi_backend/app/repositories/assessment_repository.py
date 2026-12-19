from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from sqlalchemy import Select, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.database.models import (
    AssessmentCriterionRecord,
    AssessmentResultRecord,
    AssessmentSessionRecord,
    ExaminerRecord,
    SessionRecord,
    StudentRecord,
    utc_now,
)
from app.core.utils import utc_iso
from app.database.orm import OrmDatabase
from app.domain.enums import AssessmentResultStatus
from app.domain.mark_sheet_workbook import MarkSheetResultRow
from app.domain.results_export import CriterionExportRow, ResultsExportFilter


def _communication_rubric_id(payload: dict[str, Any]) -> str | None:
    """Which parsed communication rubric produced this session's marks.

    Recorded on the ``communicationScores`` output by the scoring step, so it
    is written in the same commit as the artefact it describes. Sessions
    written before that moved carry it at the top level; read both.
    """
    output = (payload.get("outputs") or {}).get("communicationScores")
    if isinstance(output, dict) and output.get("rubricAssetId"):
        return str(output["rubricAssetId"])
    legacy = payload.get("communicationRubricAssetId")
    return str(legacy) if legacy else None


class AssessmentRepository:
    def __init__(self, database: OrmDatabase) -> None:
        self.database = database

    async def upsert_assessment(
        self,
        *,
        session: dict[str, Any],
        results: list[dict[str, Any]],
    ) -> None:
        now = utc_now()
        async with self.database.transaction() as db_session:
            student = await self._get_or_create_student(db_session, session, now)
            examiner = await self._get_or_create_examiner(db_session, now)
            assessment = await self._get_or_create_assessment(db_session, session, student.id, now)
            self._update_assessment(assessment, session, student.id, now)

            for result_payload in results:
                await self._upsert_result(
                    db_session,
                    assessment.id,
                    examiner.id,
                    result_payload,
                    now,
                )

    async def _get_or_create_student(
        self,
        session: AsyncSession,
        payload: dict[str, Any],
        now,
    ) -> StudentRecord:
        external_id = str(payload.get("studentId") or payload.get("id"))
        display_name = str(payload.get("studentName") or payload.get("name") or external_id)
        student = await session.scalar(select(StudentRecord).where(StudentRecord.external_id == external_id))
        if student is None:
            student = StudentRecord(
                id=str(uuid4()),
                external_id=external_id,
                display_name=display_name,
                created_at=now,
                updated_at=now,
            )
            session.add(student)
        else:
            student.display_name = display_name
            student.updated_at = now
        await session.flush()
        return student

    async def _get_or_create_examiner(self, session: AsyncSession, now) -> ExaminerRecord:
        external_id = "ai-pipeline"
        examiner = await session.scalar(select(ExaminerRecord).where(ExaminerRecord.external_id == external_id))
        if examiner is None:
            examiner = ExaminerRecord(
                id=str(uuid4()),
                external_id=external_id,
                display_name="AI Pipeline",
                examiner_type="ai",
                created_at=now,
                updated_at=now,
            )
            session.add(examiner)
        else:
            examiner.updated_at = now
        await session.flush()
        return examiner

    async def _get_or_create_assessment(
        self,
        session: AsyncSession,
        payload: dict[str, Any],
        student_id: str,
        now,
    ) -> AssessmentSessionRecord:
        session_id = str(payload["id"])
        assessment = await session.get(AssessmentSessionRecord, session_id)
        if assessment is not None:
            return assessment
        assessment = AssessmentSessionRecord(
            id=session_id,
            student_id=student_id,
            status=str(payload.get("status") or "unknown"),
            created_at=now,
            updated_at=now,
        )
        session.add(assessment)
        await session.flush()
        return assessment

    @staticmethod
    def _update_assessment(
        assessment: AssessmentSessionRecord,
        payload: dict[str, Any],
        student_id: str,
        now,
    ) -> None:
        files = payload.get("files") or {}
        case_study = files.get("caseStudy") or {}
        video = files.get("video") or {}
        assessment.student_id = student_id
        assessment.case_study_rubric_id = case_study.get("rubricAssetId") or None
        assessment.communication_rubric_id = _communication_rubric_id(payload)
        assessment.parent_session_id = payload.get("parentSessionId") or None
        assessment.workflow = payload.get("workflow") or (payload.get("clipSource") or {}).get("workflow")
        assessment.status = str(payload.get("status") or "unknown")
        assessment.session_name = payload.get("name") or None
        assessment.video_file_name = video.get("fileName") or video.get("originalName")
        assessment.case_study_file_name = case_study.get("fileName") or case_study.get("originalName")
        assessment.session_json_path = payload.get("sessionJsonPath") or None
        assessment.payload_json = {
            "pipeline": payload.get("pipeline") or {},
            "job": payload.get("job") or None,
            "upload": payload.get("upload") or None,
            "clipSource": payload.get("clipSource") or None,
        }
        assessment.updated_at = now

    async def _upsert_result(
        self,
        session: AsyncSession,
        assessment_session_id: str,
        examiner_id: str,
        payload: dict[str, Any],
        now,
    ) -> None:
        result_type = str(payload["resultType"])
        result = await session.scalar(
            select(AssessmentResultRecord).where(
                AssessmentResultRecord.assessment_session_id == assessment_session_id,
                AssessmentResultRecord.result_type == result_type,
            )
        )
        if result is None:
            result = AssessmentResultRecord(
                id=str(uuid4()),
                assessment_session_id=assessment_session_id,
                examiner_id=examiner_id,
                result_type=result_type,
                created_at=now,
                updated_at=now,
            )
            session.add(result)
            await session.flush()

        result.examiner_id = examiner_id
        result.status = str(payload.get("status") or AssessmentResultStatus.COMPLETED)
        result.score_total = self._float_or_none(payload.get("scoreTotal"))
        result.score_max = self._float_or_none(payload.get("scoreMax"))
        result.pass_fail = self._str_or_none(payload.get("passFail"))
        result.output_path = self._str_or_none(payload.get("outputPath"))
        result.payload_json = payload.get("payload") or {}
        result.updated_at = now
        await session.flush()

        await session.execute(delete(AssessmentCriterionRecord).where(AssessmentCriterionRecord.result_id == result.id))
        for index, criterion in enumerate(payload.get("criteria") or [], start=1):
            session.add(
                AssessmentCriterionRecord(
                    id=str(uuid4()),
                    result_id=result.id,
                    criterion_index=index,
                    criterion_key=self._str_or_none(criterion.get("criterionKey")),
                    label=self._str_or_none(criterion.get("label")),
                    score=self._float_or_none(criterion.get("score")),
                    max_score=self._float_or_none(criterion.get("maxScore")),
                    passed=self._bool_or_none(criterion.get("passed")),
                    is_critical=self._bool_or_none(criterion.get("isCritical")),
                    score_label=self._str_or_none(criterion.get("scoreLabel")),
                    timestamp=self._str_or_none(criterion.get("timestamp")),
                    evidence=self._str_or_none(criterion.get("evidence")),
                    payload_json=criterion.get("payload") or {},
                    created_at=now,
                )
            )

    async def delete_for_session(self, session_id: str) -> bool:
        """Wipe every assessment row tied to a session: the criteria, the
        results, and the assessment_session itself. Deletes children before
        parents explicitly rather than leaning on ORM cascade (a bulk ``delete``
        statement bypasses relationship cascades), satisfying foreign-key
        enforcement on both SQLite and PostgreSQL without orphaned rows."""
        async with self.database.transaction() as db_session:
            assessment = await db_session.get(AssessmentSessionRecord, session_id)
            if assessment is None:
                return False
            result_ids = (
                await db_session.scalars(
                    select(AssessmentResultRecord.id).where(
                        AssessmentResultRecord.assessment_session_id == session_id
                    )
                )
            ).all()
            if result_ids:
                await db_session.execute(
                    delete(AssessmentCriterionRecord).where(
                        AssessmentCriterionRecord.result_id.in_(result_ids)
                    )
                )
            await db_session.execute(
                delete(AssessmentResultRecord).where(
                    AssessmentResultRecord.assessment_session_id == session_id
                )
            )
            await db_session.delete(assessment)
        return True

    # Analytics rows are read as one page for the client-side cross-tab
    # filtering CLAUDE.md documents ("Analytics filters are over recordings,
    # students, and the cascade between them") — a keyset cursor here, like
    # the session and job listings use, would break the very cohort
    # aggregation this page exists for. This cap is a backstop against
    # unbounded growth over a deployment's lifetime, not a pagination
    # contract: high enough that no real cohort should ever reach it, so a
    # deployment that somehow does keeps its most recent history rather than
    # the response growing without bound.
    MAX_RESULT_ROWS = 20_000

    async def list_result_rows(self) -> list[dict[str, Any]]:
        """Flat per-result rows joined with session + student, for analytics.

        Every row also names the *recording* it belongs to — ``rootSessionId``,
        ``rootSessionName``, ``rootSessionCreatedAt``. Two different things are
        called a session around an assessment: the *scored* session
        (``sessionId`` — a clip child for a long recording, the upload itself
        otherwise; one per student) and the recording that scored session was
        cut from. The recording of a long workflow is never scored itself, so
        it has no ``assessment_sessions`` row and its name lives only in
        ``sessions``; without this join the analytics page could only group by
        the child ids, and its session filter listed "Constipation run 1" once
        per clip instead of once.

        The root is resolved with a LEFT OUTER JOIN: a child whose parent row
        has since been deleted still comes back, with the root name unresolved
        rather than the row missing. For a standard session the root *is* the
        session, and its live ``sessions.name`` is preferred over the
        ``session_name`` snapshot taken at scoring time, so a rename after
        completion shows in the filter without a re-run.
        """
        root_id = func.coalesce(AssessmentSessionRecord.parent_session_id, AssessmentSessionRecord.id)
        # The scored session's own live row: its name outranks the snapshot
        # taken at scoring time, so a write path that bypassed the rename
        # cascade (or a session older than it) cannot show a stale name.
        live = aliased(SessionRecord)
        # Columns, not entities: each of the four tables carries a whole JSON
        # document (score sheets, session payloads) that no analytics row
        # returns, and this reads up to MAX_RESULT_ROWS of them in one go.
        async with self.database.session() as db_session:
            rows = await db_session.execute(
                select(
                    AssessmentSessionRecord.id,
                    AssessmentSessionRecord.session_name,
                    AssessmentSessionRecord.workflow,
                    AssessmentSessionRecord.parent_session_id,
                    AssessmentSessionRecord.created_at,
                    StudentRecord.id.label("student_id"),
                    StudentRecord.display_name.label("student_name"),
                    AssessmentResultRecord.result_type,
                    AssessmentResultRecord.status,
                    AssessmentResultRecord.score_total,
                    AssessmentResultRecord.score_max,
                    AssessmentResultRecord.pass_fail,
                    SessionRecord.id.label("root_id"),
                    SessionRecord.name.label("root_name"),
                    SessionRecord.created_at.label("root_created_at"),
                    live.name.label("live_name"),
                )
                .select_from(AssessmentResultRecord)
                .join(
                    AssessmentSessionRecord,
                    AssessmentResultRecord.assessment_session_id == AssessmentSessionRecord.id,
                )
                .join(StudentRecord, AssessmentSessionRecord.student_id == StudentRecord.id)
                .outerjoin(SessionRecord, SessionRecord.id == root_id)
                .outerjoin(live, live.id == AssessmentSessionRecord.id)
                .order_by(AssessmentSessionRecord.created_at.desc())
                .limit(self.MAX_RESULT_ROWS)
            )
            return [
                {
                    "sessionId": row.id,
                    "sessionName": row.live_name or row.session_name,
                    "studentId": row.student_id,
                    "studentName": self._student_name(row),
                    "resultType": row.result_type,
                    "status": row.status,
                    "scoreTotal": row.score_total,
                    "scoreMax": row.score_max,
                    "passFail": row.pass_fail,
                    "workflow": row.workflow,
                    "parentSessionId": row.parent_session_id,
                    "createdAt": utc_iso(row.created_at) if row.created_at else None,
                    **self._root_session_fields(row),
                }
                for row in rows.all()
            ]

    # Rows the database hands over per round trip while an export streams.
    EXPORT_FETCH_SIZE = 2_000

    async def count_criterion_export_rows(self, export_filter: ResultsExportFilter) -> int:
        """How many rows :meth:`stream_criterion_export_rows` would yield —
        asked first so an over-large export is refused before it starts."""
        counted = self._criterion_export_query(export_filter).order_by(None).subquery()
        async with self.database.session() as db_session:
            return int(await db_session.scalar(select(func.count()).select_from(counted)) or 0)

    def read_snapshot(self):
        """One read transaction to run several export queries in, so they all
        see the same data (see :meth:`OrmDatabase.read_snapshot`)."""
        return self.database.read_snapshot()

    async def stream_criterion_export_rows(
        self, export_filter: ResultsExportFilter, *, snapshot: AsyncSession | None = None
    ) -> AsyncIterator[CriterionExportRow]:
        """Every criterion row the filter keeps, in export order — recording
        date, recording, scored session, result type, criterion number — as a
        stream, so a whole exam is never held in memory at once.

        A result with no criterion rows comes back once with its criterion
        fields empty (an outer join), so a scored student is never silently
        absent. Like :meth:`list_result_rows` this selects columns only: the
        score-sheet JSON on the result and criterion rows is never loaded.

        Pass the session from :meth:`read_snapshot` as ``snapshot`` to read
        inside that transaction; without it the query runs on its own session.
        """
        query = self._criterion_export_query(export_filter).execution_options(yield_per=self.EXPORT_FETCH_SIZE)
        if snapshot is not None:
            async for item in self._export_rows(snapshot, query):
                yield item
            return
        async with self.database.session() as db_session:
            async for item in self._export_rows(db_session, query):
                yield item

    async def _export_rows(self, db_session: AsyncSession, query: Select[Any]) -> AsyncIterator[CriterionExportRow]:
        rows = await db_session.stream(query)
        async for row in rows:
            root = self._root_session_fields(row)
            yield CriterionExportRow(
                result_id=row.result_id,
                root_session_id=root["rootSessionId"],
                root_session_name=root["rootSessionName"],
                root_session_created_at=root["rootSessionCreatedAt"],
                session_id=row.id,
                student_name=row.student_name,
                result_type=row.result_type,
                result_total=row.score_total,
                result_max=row.score_max,
                result_pass_fail=row.pass_fail,
                criterion_index=row.criterion_index,
                criterion_label=row.label,
                score=row.score,
                max_score=row.max_score,
                passed=row.passed,
                is_critical=row.is_critical,
                score_label=row.score_label,
                timestamp=row.timestamp,
            )

    @staticmethod
    def _criterion_export_query(export_filter: ResultsExportFilter) -> Select[Any]:
        root_id = func.coalesce(AssessmentSessionRecord.parent_session_id, AssessmentSessionRecord.id)
        query = (
            select(
                AssessmentSessionRecord.id,
                AssessmentSessionRecord.parent_session_id,
                AssessmentSessionRecord.session_name,
                AssessmentSessionRecord.created_at,
                StudentRecord.display_name.label("student_name"),
                AssessmentResultRecord.id.label("result_id"),
                AssessmentResultRecord.result_type,
                AssessmentResultRecord.score_total,
                AssessmentResultRecord.score_max,
                AssessmentResultRecord.pass_fail,
                AssessmentCriterionRecord.criterion_index,
                AssessmentCriterionRecord.label,
                AssessmentCriterionRecord.score,
                AssessmentCriterionRecord.max_score,
                AssessmentCriterionRecord.passed,
                AssessmentCriterionRecord.is_critical,
                AssessmentCriterionRecord.score_label,
                AssessmentCriterionRecord.timestamp,
                SessionRecord.id.label("root_id"),
                SessionRecord.name.label("root_name"),
                SessionRecord.created_at.label("root_created_at"),
            )
            .select_from(AssessmentResultRecord)
            .join(
                AssessmentSessionRecord,
                AssessmentResultRecord.assessment_session_id == AssessmentSessionRecord.id,
            )
            .join(StudentRecord, AssessmentSessionRecord.student_id == StudentRecord.id)
            .outerjoin(SessionRecord, SessionRecord.id == root_id)
            .outerjoin(AssessmentCriterionRecord, AssessmentCriterionRecord.result_id == AssessmentResultRecord.id)
            .order_by(
                func.coalesce(SessionRecord.created_at, AssessmentSessionRecord.created_at),
                root_id,
                AssessmentSessionRecord.created_at,
                AssessmentSessionRecord.id,
                AssessmentResultRecord.result_type,
                AssessmentCriterionRecord.criterion_index,
                AssessmentCriterionRecord.id,
            )
        )
        return AssessmentRepository._apply_export_filter(query, export_filter, root_id)

    @staticmethod
    def _apply_export_filter(query: Select[Any], export_filter: ResultsExportFilter, root_id: Any) -> Select[Any]:
        """The filter's dimensions as WHERE clauses — shared by the CSV export
        and the mark-sheet workbook, so both keep exactly the same results."""
        query = query.where(AssessmentResultRecord.result_type.in_([kind.value for kind in export_filter.result_types]))
        if export_filter.root_session_ids:
            query = query.where(root_id.in_(export_filter.root_session_ids))
        if export_filter.session_ids:
            query = query.where(AssessmentSessionRecord.id.in_(export_filter.session_ids))
        if export_filter.student_ids:
            query = query.where(StudentRecord.id.in_(export_filter.student_ids))
        if export_filter.created_from is not None:
            query = query.where(AssessmentSessionRecord.created_at >= export_filter.created_from)
        if export_filter.created_until is not None:
            query = query.where(AssessmentSessionRecord.created_at < export_filter.created_until)
        return query

    # Criterion rows are fetched for this many results per IN (...) list,
    # comfortably under every backend's bound-parameter limit.
    MARK_SHEET_ID_BATCH = 500

    def _mark_sheet_query(self, export_filter: ResultsExportFilter) -> Select[Any]:
        root_id = func.coalesce(AssessmentSessionRecord.parent_session_id, AssessmentSessionRecord.id)
        live = aliased(SessionRecord)
        query = (
            select(
                AssessmentSessionRecord.id,
                AssessmentSessionRecord.parent_session_id,
                AssessmentSessionRecord.session_name,
                AssessmentSessionRecord.created_at,
                AssessmentSessionRecord.payload_json.label("assessment_payload"),
                StudentRecord.display_name.label("student_name"),
                AssessmentResultRecord.id.label("result_id"),
                AssessmentResultRecord.result_type,
                AssessmentResultRecord.payload_json.label("sheet"),
                SessionRecord.id.label("root_id"),
                SessionRecord.name.label("root_name"),
                SessionRecord.created_at.label("root_created_at"),
                live.name.label("live_name"),
            )
            .select_from(AssessmentResultRecord)
            .join(
                AssessmentSessionRecord,
                AssessmentResultRecord.assessment_session_id == AssessmentSessionRecord.id,
            )
            .join(StudentRecord, AssessmentSessionRecord.student_id == StudentRecord.id)
            .outerjoin(SessionRecord, SessionRecord.id == root_id)
            .outerjoin(live, live.id == AssessmentSessionRecord.id)
            .order_by(AssessmentSessionRecord.created_at, AssessmentSessionRecord.id, AssessmentResultRecord.result_type)
        )
        return self._apply_export_filter(query, export_filter, root_id)

    async def count_mark_sheet_results(self, export_filter: ResultsExportFilter) -> int:
        counted = self._mark_sheet_query(export_filter).order_by(None).subquery()
        async with self.database.session() as db_session:
            return int(await db_session.scalar(select(func.count()).select_from(counted)) or 0)

    async def read_mark_sheet_rows(
        self, export_filter: ResultsExportFilter
    ) -> tuple[list[MarkSheetResultRow], dict[str, dict[str, float]]]:
        """Every scored result the filter keeps, with its criteria and its score
        sheet, plus where each clip sits in its recording
        (``{recording id: {clip id: start seconds}}``) so a mark sheet lists the
        students in the order the exam ran. All read in one snapshot.

        Unlike the CSV export this loads the score-sheet JSON — the feedback and
        the communication scale live only there — so the caller bounds it with
        :meth:`count_mark_sheet_results` first.
        """
        async with self.database.read_snapshot() as db_session:
            results = (await db_session.execute(self._mark_sheet_query(export_filter))).all()
            criteria: dict[str, list[dict[str, Any]]] = {}
            result_ids = [row.result_id for row in results]
            for start in range(0, len(result_ids), self.MARK_SHEET_ID_BATCH):
                batch = result_ids[start : start + self.MARK_SHEET_ID_BATCH]
                rows = await db_session.execute(
                    select(
                        AssessmentCriterionRecord.result_id,
                        AssessmentCriterionRecord.criterion_index,
                        AssessmentCriterionRecord.label,
                        AssessmentCriterionRecord.score,
                        AssessmentCriterionRecord.passed,
                        AssessmentCriterionRecord.is_critical,
                        AssessmentCriterionRecord.score_label,
                    )
                    .where(AssessmentCriterionRecord.result_id.in_(batch))
                    .order_by(AssessmentCriterionRecord.result_id, AssessmentCriterionRecord.criterion_index)
                )
                for item in rows.all():
                    criteria.setdefault(item.result_id, []).append(
                        {
                            "criterion_index": item.criterion_index,
                            "label": item.label,
                            "score": item.score,
                            "passed": item.passed,
                            "is_critical": item.is_critical,
                            "score_label": item.score_label,
                        }
                    )
            parent_ids = sorted({row.parent_session_id for row in results if row.parent_session_id})
            clip_positions: dict[str, dict[str, float]] = {}
            for start in range(0, len(parent_ids), self.MARK_SHEET_ID_BATCH):
                batch = parent_ids[start : start + self.MARK_SHEET_ID_BATCH]
                parents = await db_session.execute(
                    select(SessionRecord.id, SessionRecord.payload).where(SessionRecord.id.in_(batch))
                )
                for parent in parents.all():
                    clip_positions[parent.id] = self._clip_starts(parent.payload)

        mark_rows = []
        for row in results:
            root = self._root_session_fields(row)
            clip = (row.assessment_payload or {}).get("clipSource") if isinstance(row.assessment_payload, dict) else None
            clip = clip if isinstance(clip, dict) else {}
            mark_rows.append(
                MarkSheetResultRow(
                    recording_id=root["rootSessionId"],
                    recording_name=root["rootSessionName"],
                    recording_created_at=root["rootSessionCreatedAt"],
                    session_id=row.id,
                    student_name=self._student_name(row),
                    assessed_at=utc_iso(row.created_at) if row.created_at else None,
                    clip_id=self._str_or_none(clip.get("clipId")),
                    clip_label=self._str_or_none(clip.get("label")),
                    result_type=row.result_type,
                    sheet=row.sheet if isinstance(row.sheet, dict) else {},
                    criteria=tuple(criteria.get(row.result_id, ())),
                )
            )
        return mark_rows, clip_positions

    @staticmethod
    def _clip_starts(payload: Any) -> dict[str, float]:
        outputs = payload.get("outputs") if isinstance(payload, dict) else None
        clips = outputs.get("videoClips") if isinstance(outputs, dict) else None
        starts: dict[str, float] = {}
        for clip in clips if isinstance(clips, list) else ():
            if not isinstance(clip, dict) or clip.get("id") is None:
                continue
            try:
                starts[str(clip["id"])] = float(clip.get("start"))
            except (TypeError, ValueError):
                continue
        return starts

    @staticmethod
    def _student_name(row: Any) -> str:
        """The student's name, following the session name only while derived from it.

        A display name equal to the scoring-time session name was derived from
        it (an explicit student name never is), so it tracks the live name too.
        """
        if row.live_name and row.student_name == row.session_name:
            return row.live_name
        return row.student_name

    @staticmethod
    def _root_session_fields(row: Any) -> dict[str, Any]:
        """The recording an assessment row belongs to, for grouping.

        ``row`` carries the live ``sessions`` columns for the parent (a clip
        child) or for the assessment's own id (a standard session) as
        ``root_id`` / ``root_name`` / ``root_created_at``; ``root_id`` is
        ``None`` when that row is gone. A standard session with no live row
        still has a name — the snapshot ``session_name`` — but a child with no
        parent row does not, and reporting the child's own name there would let
        one clip pose as a whole recording.
        """
        is_child = bool(row.parent_session_id)
        if row.root_id is not None:
            name = row.root_name
            created_at = row.root_created_at
        else:
            name = None if is_child else row.session_name
            created_at = None if is_child else row.created_at
        return {
            "rootSessionId": row.parent_session_id or row.id,
            "rootSessionName": name,
            "rootSessionCreatedAt": utc_iso(created_at) if created_at else None,
        }

    @staticmethod
    def _float_or_none(value: Any) -> float | None:
        if value is None or value == "":
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _bool_or_none(value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        if value is None or value == "":
            return None
        token = str(value).strip().lower()
        if token in {"true", "yes", "y", "1", "pass", "passed"}:
            return True
        if token in {"false", "no", "n", "0", "fail", "failed"}:
            return False
        return None

    @staticmethod
    def _str_or_none(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None
