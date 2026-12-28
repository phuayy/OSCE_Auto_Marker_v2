from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from sqlalchemy import ColumnElement, Select, String, case, cast, delete, exists, func, or_, select, text, tuple_
from sqlalchemy.exc import IntegrityError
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
from app.core.exceptions import SessionDeletedError
from app.core.utils import utc_iso
from app.database.orm import OrmDatabase
from app.domain.enums import AssessmentResultStatus
from app.domain.mark_sheet import ScoredStudentInfo
from app.domain.results_export import CriterionExportRow, ResultsExportFilter, ScoredResultType
from app.repositories.session_repository import LOADED_VERSION_KEY
from app.repositories.upsert import insert_for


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


def _student_external_id(session: dict[str, Any]) -> str:
    return str(session.get("studentId") or session.get("id"))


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
            await self._claim_session(db_session, session)
            student_id = await self._upsert_student(db_session, session, now)
            examiner_id = await self._upsert_examiner(db_session, now)
            assessment = await self._get_or_create_assessment(db_session, session, student_id, now)
            self._update_assessment(assessment, session, student_id, now)

            for result_payload in results:
                await self._upsert_result(
                    db_session,
                    assessment.id,
                    examiner_id,
                    result_payload,
                    now,
                )

    async def _claim_session(self, db_session: AsyncSession, session: dict[str, Any]) -> None:
        """Hold the session's row until its marks are stored, so a delete runs
        wholly before or wholly after them. A document read from a row that is
        gone since is refused, as ``SessionRepository.write`` refuses it:
        storing the marks would bring a deleted student's name back."""
        await self.database.ensure_write_locked(db_session)
        session_id = str(session["id"])
        # KEY SHARE is enough: it conflicts with a delete, not with the
        # ordinary writes of the run's own steps. Taken first, before any row
        # or change counter a rename could be waiting on us for.
        row = await db_session.scalar(
            select(SessionRecord.id)
            .where(SessionRecord.id == session_id)
            .with_for_update(read=True, key_share=True)
        )
        if row is None and session.get(LOADED_VERSION_KEY):
            raise SessionDeletedError(session_id)

    async def _upsert_student(self, db_session: AsyncSession, payload: dict[str, Any], now) -> str:
        external_id = _student_external_id(payload)
        display_name = str(payload.get("studentName") or payload.get("name") or external_id)
        stmt = insert_for(self.database, StudentRecord).values(
            id=str(uuid4()), external_id=external_id, display_name=display_name, created_at=now, updated_at=now
        )
        return await db_session.scalar(
            stmt.on_conflict_do_update(
                index_elements=["external_id"], set_={"display_name": display_name, "updated_at": now}
            ).returning(StudentRecord.id)
        )

    async def _upsert_examiner(self, db_session: AsyncSession, now) -> str:
        stmt = insert_for(self.database, ExaminerRecord).values(
            id=str(uuid4()),
            external_id="ai-pipeline",
            display_name="AI Pipeline",
            examiner_type="ai",
            created_at=now,
            updated_at=now,
        )
        return await db_session.scalar(
            stmt.on_conflict_do_update(index_elements=["external_id"], set_={"updated_at": now}).returning(ExaminerRecord.id)
        )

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

    async def delete_student_of(self, session: dict[str, Any]) -> None:
        """Forget the student a deleted session was scored for, unless another
        assessment still names them.

        For a deleted session only: a re-run or re-score also drops the
        assessment rows, but the student row stays so its id does not change.
        The foreign key is the check: ``assessment_sessions.student_id`` has no
        index, so asking first would read that table twice."""
        async with self.database.transaction() as db_session:
            await self.database.ensure_write_locked(db_session)
            try:
                async with db_session.begin_nested():
                    await db_session.execute(
                        delete(StudentRecord).where(StudentRecord.external_id == _student_external_id(session))
                    )
            except IntegrityError:
                pass

    async def delete_orphaned_students(self) -> int:
        """Remove the student rows that session deletes used to leave behind.

        A student is kept while an assessment names them or their session still
        exists: a session being re-run has no assessment rows until it is
        scored again. A student is stored in the transaction that stores its
        assessment, and only once its session is committed, so no snapshot
        shows one being created without one of the two.

        ``assessment_sessions.student_id`` has no index, so the assessed
        students are read once as a set, never looked up per student. SQLite
        would still read the whole table for each row it deletes, to check the
        foreign key, so there the deletes run under an index that is dropped
        before the commit. PostgreSQL checks the key some twenty times faster,
        and its index would lock the table against a worker storing marks."""
        orphans = (
            select(StudentRecord.id)
            .where(~exists().where(SessionRecord.id == StudentRecord.external_id))
            .except_(select(AssessmentSessionRecord.student_id))
        )
        async with self.database.transaction() as db_session:
            await self.database.ensure_write_locked(db_session)
            if await db_session.scalar(orphans.limit(1)) is None:
                return 0
            on_sqlite = self.database.engine.dialect.name == "sqlite"
            if on_sqlite:
                await db_session.execute(text("CREATE INDEX sweep_student_id ON assessment_sessions (student_id)"))
            result = await db_session.execute(delete(StudentRecord).where(StudentRecord.id.in_(orphans)))
            if on_sqlite:
                await db_session.execute(text("DROP INDEX sweep_student_id"))
        return int(result.rowcount or 0)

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

        A clip child an earlier split left behind is not among them
        (:meth:`_is_counted`).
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
                .where(self._is_counted())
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

    async def mark_sheet_details(
        self, export_filter: ResultsExportFilter, *, snapshot: AsyncSession
    ) -> tuple[dict[str, ScoredStudentInfo], dict[str, list[Any]]]:
        """What the Excel mark sheet needs beyond the criterion rows: each
        scored session's case study, feedback and communication scale, and each
        recording's clip list. Read as JSON paths, so no whole score sheet or
        session document is loaded."""
        sheet = AssessmentResultRecord.payload_json
        rows = await snapshot.execute(
            self._filtered(
                select(
                    AssessmentSessionRecord.id,
                    AssessmentSessionRecord.parent_session_id,
                    AssessmentSessionRecord.case_study_file_name,
                    AssessmentSessionRecord.payload_json["clipSource", "clipId"].as_string().label("clip_id"),
                    AssessmentResultRecord.result_type,
                    sheet["keep_start_stop"].label("keep_start_stop"),
                    sheet["overall_summary"].as_string().label("overall_summary"),
                    sheet["scoring_scale"].label("scoring_scale"),
                    sheet["scoring_summary", "pass_threshold"].label("pass_threshold"),
                )
                .select_from(AssessmentResultRecord)
                .join(
                    AssessmentSessionRecord,
                    AssessmentResultRecord.assessment_session_id == AssessmentSessionRecord.id,
                )
                .join(StudentRecord, AssessmentSessionRecord.student_id == StudentRecord.id),
                export_filter,
            )
        )
        fields: dict[str, dict[str, Any]] = {}
        for row in rows:
            info = fields.setdefault(
                row.id,
                {
                    "session_id": row.id,
                    "root_session_id": row.parent_session_id or row.id,
                    "is_clip": bool(row.parent_session_id),
                    "clip_id": row.clip_id,
                    "case_study_file_name": row.case_study_file_name,
                },
            )
            if row.result_type == ScoredResultType.COMMUNICATION:
                info["scoring_scale"] = row.scoring_scale
                info["pass_threshold"] = row.pass_threshold
                info["communication_comment"] = row.overall_summary or ""
            elif isinstance(row.keep_start_stop, dict):
                info["keep_start_stop"] = row.keep_start_stop
        infos = {session_id: ScoredStudentInfo(**info) for session_id, info in fields.items()}

        recordings = {info.root_session_id for info in infos.values() if info.is_clip}
        clip_lists = await snapshot.execute(
            select(SessionRecord.id, SessionRecord.payload["outputs", "videoClips"].label("clips")).where(
                SessionRecord.id.in_(recordings)
            )
        )
        return infos, {row.id: row.clips for row in clip_lists if isinstance(row.clips, list)}

    @staticmethod
    def _root_id() -> Any:
        """The recording a scored session belongs to: its parent, or itself."""
        return func.coalesce(AssessmentSessionRecord.parent_session_id, AssessmentSessionRecord.id)

    def _is_counted(self) -> ColumnElement[bool]:
        """True unless the scored session is a clip an earlier split left behind:
        :func:`app.domain.sessions.is_superseded_clip`, in SQL.

        The clip ids of every recording with a scored clip are read once, as one
        (recording, clip) table, not once per row.
        """
        recording = aliased(SessionRecord)
        scored_clip = aliased(AssessmentSessionRecord)
        if self.database.engine.dialect.name == "postgresql":
            stored = recording.payload["outputs", "videoClips"]
            clip = func.json_array_elements(case((func.json_typeof(stored) == "array", stored))).table_valued("value")
            clip_id = clip.c.value.op("->>")("id")
        else:
            clip = func.json_each(recording.payload, "$.outputs.videoClips").table_valued("value", "type")
            clip_id = cast(case((clip.c.type == "object", func.json_extract(clip.c.value, "$.id"))), String)
        current = (
            select(recording.id.label("recording_id"), clip_id.label("clip_id"))
            .select_from(recording)
            .join(clip, clip_id != "")
            .where(recording.id.in_(select(scored_clip.parent_session_id)))
            .cte("current_clips")
        )
        parent = AssessmentSessionRecord.parent_session_id
        own_clip = cast(AssessmentSessionRecord.payload_json["clipSource", "clipId"].as_string(), String)
        return or_(
            parent.is_(None),
            func.coalesce(own_clip, "") == "",
            parent.not_in(select(current.c.recording_id)),
            tuple_(parent, own_clip).in_(select(current.c.recording_id, current.c.clip_id)),
        )

    def _criterion_export_query(self, export_filter: ResultsExportFilter) -> Select[Any]:
        root_id = self._root_id()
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
        return self._filtered(query, export_filter)

    def _filtered(self, query: Select[Any], export_filter: ResultsExportFilter) -> Select[Any]:
        """Keep what counts and the filter keeps, in a query over results,
        their scored sessions and students."""
        query = query.where(
            AssessmentResultRecord.result_type.in_([kind.value for kind in export_filter.result_types]),
            self._is_counted(),
        )
        if export_filter.root_session_ids:
            query = query.where(self._root_id().in_(export_filter.root_session_ids))
        if export_filter.session_ids:
            query = query.where(AssessmentSessionRecord.id.in_(export_filter.session_ids))
        if export_filter.student_ids:
            query = query.where(StudentRecord.id.in_(export_filter.student_ids))
        if export_filter.created_from is not None:
            query = query.where(AssessmentSessionRecord.created_at >= export_filter.created_from)
        if export_filter.created_until is not None:
            query = query.where(AssessmentSessionRecord.created_at < export_filter.created_until)
        return query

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
