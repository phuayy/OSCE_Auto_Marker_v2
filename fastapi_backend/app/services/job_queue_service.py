from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import socket
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any
from uuid import uuid4

from app.core.config import Settings
from app.core.exceptions import AppError, is_retryable_failure
from app.core.logging_utils import log_context
from app.core.pagination_cursor import decode_cursor as decode_page_cursor
from app.core.pagination_cursor import encode_cursor as encode_page_cursor
from app.core.utils import exception_message, parse_iso, utc_now_iso
from app.domain.enums import JobLane, MediaPreparationStatus, TaskType
from app.domain.jobs import (
    ACTIVE_JOB_STATUSES,
    FINISHED_JOB_STATUSES,
    IN_PROGRESS_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    JobStatus,
)
from app.domain.session_lifecycle import cancel_session, fail_session
from app.domain.sessions import JOB_DRIVEN_STATUSES, LIVE_CLIP_EXPORT_STATUSES, PENDING_MEDIA_STATUSES, SessionStatus
from app.repositories.job_repository import DISPATCH_PAYLOAD_KEY, LEGACY_DISPATCH_RUN_ID_KEY, JobRepository
from app.repositories.session_repository import LOADED_VERSION_KEY
from app.services.event_service import EventService
from app.services.job_tasks import (
    JOB_TASK_TYPES,
    OCCUPYING_TASK_TYPES,
    STATUS_OWNING_TASK_TYPES,
    get_task_spec,
    occupies_session,
    queue_mirrors_session_job,
    queue_owns_session_status,
    session_busy_message,
    task_abandon,
    task_cancelled_message,
    task_final_failure,
    task_handed_on,
    task_lane,
)
from app.services.media_preparation import INTERRUPTED_MESSAGE, STOPPED_MESSAGE
from app.services.session_service import SessionPredicate, SessionService
from app.storage import ObjectStorage
from app.storage.base import source_is_purged

logger = logging.getLogger(__name__)

# Equal-jitter exponential backoff bounds for retried local job execution, to
# avoid hammering a flapping downstream when many jobs retry at once.
_RETRY_BACKOFF_BASE_SECONDS = 1.0
_RETRY_BACKOFF_CAP_SECONDS = 30.0


def compute_retry_backoff_seconds(
    attempt: int,
    *,
    base: float = _RETRY_BACKOFF_BASE_SECONDS,
    cap: float = _RETRY_BACKOFF_CAP_SECONDS,
) -> float:
    """Equal-jitter exponential backoff for retry ``attempt`` (1-based).

    Returns 0 for the first attempt (no delay) and, for retries, a value in
    ``[ceiling/2, ceiling]`` where ``ceiling = min(cap, base * 2**(attempt-1))``.
    The jitter de-synchronises many simultaneous retries (no thundering herd).
    """
    if attempt <= 1:
        return 0.0
    # Bounded: a runner waiting out a database outage has no last attempt, and
    # 2**1024 does not fit the float it is multiplied by.
    ceiling = min(cap, base * (2 ** min(attempt - 2, 64)))
    half = ceiling / 2
    return round(half + random.uniform(0, half), 3)


def _stored_object(file_meta: dict[str, Any]) -> dict[str, Any]:
    """Which object a source record names: its storage ref, minus where a copy is."""
    return {key: value for key, value in (file_meta.get("storageRef") or {}).items() if key != "localPath"}


def adopt_source_paths(current: dict[str, Any], prepared: dict[str, Any]) -> Any:
    """Session mutator: take over the local paths ``prepare_session_sources`` resolved.

    Only the paths, on the row as it is now: preparing can be a long download,
    and the snapshot in ``prepared`` predates whatever was written meanwhile
    (a finished media preparation, a swapped case study). A source that now
    names another object, or was purged, keeps its own record.
    """
    changed = False
    for kind in ("video", "caseStudy"):
        source = (prepared.get("files") or {}).get(kind) or {}
        target = (current.get("files") or {}).get(kind) or {}
        if not source.get("storageRef") or source_is_purged(target) or _stored_object(target) != _stored_object(source):
            continue
        for record, resolved, key in (
            (target, source, "absolutePath"),
            (target["storageRef"], source["storageRef"], "localPath"),
        ):
            if record.get(key) != resolved.get(key):
                record[key] = resolved.get(key)
                changed = True
    return None if changed else False


def _being_cancelled() -> bool:
    """Whether the current task was asked to stop, even if an error took the
    place of the ``CancelledError`` on its way here."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


class FinalJobFailure(RuntimeError):
    """Raised by ``run_job(raise_on_error=True)`` when the job has failed for
    good: the session is already failed and no further attempt should run.
    The Hatchet task turns it into a non-retryable error; any other exception
    that escapes means the row was requeued and Hatchet should retry."""


@dataclass(frozen=True)
class JobRunResult:
    """Outcome of a single job execution attempt.

    Returned by :meth:`JobQueueService.run_job` so the *scheduler* — not the
    executor — decides whether to run the job again. Keeping that decision out
    of ``_execute_job`` is what lets the local runner retry while the Hatchet
    path (which owns its own retry policy) is left untouched.
    """

    job: dict[str, Any] | None = None
    error: Exception | None = None

    @property
    def failed(self) -> bool:
        return self.error is not None


@dataclass(frozen=True)
class _Orphan:
    """A session that says a job is working on it, read when none was."""

    session: dict[str, Any]
    # Its jobs of the task types that would be, none queued or running.
    jobs: list[dict[str, Any]]

    def job(self, job_id: Any) -> dict[str, Any] | None:
        return next((job for job in self.jobs if job["id"] == job_id), None)

    def unchanged(self, current: dict[str, Any]) -> bool:
        """Whether ``current`` is still the document that was judged. Any write
        since may be a run admitted, a newer export's plan or another process
        settling it, so the judgement no longer holds."""
        return current.get(LOADED_VERSION_KEY) == self.session.get(LOADED_VERSION_KEY)


def _run_job_of(orphan: _Orphan) -> dict[str, Any] | None:
    """``session.job`` names the job of the current run (``_admit`` clears it)."""
    return orphan.job((orphan.session.get("job") or {}).get("id"))


def _export_job_of(orphan: _Orphan) -> dict[str, Any] | None:
    return orphan.job((orphan.session.get("clipExport") or {}).get("jobId"))


def _media_job_of(orphan: _Orphan) -> dict[str, Any] | None:
    """The media record names no job, so the last one queued is its own,
    unless the record was ``queued`` after it: that request never got a job."""
    media = ((orphan.session.get("files") or {}).get("video") or {}).get("media") or {}
    job = max(orphan.jobs, key=lambda job: job["queuedAt"] or "", default=None)
    if job is not None and media.get("status") == MediaPreparationStatus.QUEUED:
        requested, queued = parse_iso(media.get("updatedAt")), parse_iso(job["queuedAt"])
        if requested is not None and queued is not None and queued < requested:
            return None
    return job


class JobQueueService:
    def __init__(
        self,
        settings: Settings,
        repository: JobRepository,
        events: EventService,
        sessions: SessionService,
        storage: ObjectStorage,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.events = events
        self.sessions = sessions
        self.storage = storage
        self.pipeline: Any = None
        self.clips: Any = None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._worker_id = f"{socket.gethostname()}:{uuid4()}"
        # Leases of the runs executing in this process right now.
        self._live_leases: set[str] = set()
        self._lane_semaphores: dict[JobLane, asyncio.Semaphore] = {}
        # Serialises the find_active -> insert critical section so two concurrent
        # enqueue/create calls for the same session cannot both create a job.
        self._enqueue_lock = asyncio.Lock()

    def bind_handlers(self, *, pipeline: Any, clips: Any) -> None:
        self.pipeline = pipeline
        self.clips = clips

    async def startup(self, *, dispatch_queued: bool = True, recover_interrupted: bool = True) -> None:
        await self.repository.initialize()
        if recover_interrupted:
            queued_jobs = await self.repository.recover_interrupted_jobs()
            # Only the process that owns recovery may judge sessions however
            # recently they were written: a Hatchet worker booting beside a live
            # API would otherwise fail one the API is admitting right now. Runs
            # after recovery (so requeued rows count as in progress) and before
            # dispatch (so a job that fails on claim finds its session already
            # reconciled).
            await self.reconcile_orphans()
        else:
            queued_jobs = await self.repository.list_queued()
        if dispatch_queued:
            for job in queued_jobs:
                await self._dispatch(job)

    async def reconcile_orphans(self, *, untouched_for_seconds: int | None = None) -> None:
        """Settle every session, video conversion and clip export that says a
        job is working on it when none is.

        A job's end is two writes, its row and then the session, and so is an
        admission, the session and then the job. A database error or a crash
        between the two leaves a session nothing will ever write again: it
        shows "Processing…", cannot be opened, and a re-run is refused as
        in-flight. The job rows are the authority. When the job the session was
        waiting for has ended, its outcome is the session's; when there is no
        such job, the session failed.

        ``untouched_for_seconds`` is for a sweep beside live requests
        (``stale_job_reaper_loop``), where a recent write may be the first of
        such a pair with the second on its way. At startup nothing is running
        and it is ``None``: a restart is then also why a job is missing.
        """
        await self.reconcile_orphaned_sessions(untouched_for_seconds=untouched_for_seconds)
        await self.reconcile_orphaned_media(untouched_for_seconds=untouched_for_seconds)
        await self.reconcile_orphaned_exports(untouched_for_seconds=untouched_for_seconds)

    async def reconcile_orphaned_sessions(self, *, untouched_for_seconds: int | None = None) -> list[str]:
        """Settle sessions in flight that no job row can move.

        Only a queued or running job of a task type that owns session status
        can: a side task (``prepare_media``, ``export_clips``) never writes
        ``status``, and a job still waiting for its upload is never dispatched.
        """
        reason = "was interrupted by a server restart" if untouched_for_seconds is None else "stopped before it finished"
        lost = f"Processing {reason} and no job remains to resume it. Re-run the session to score it again."

        async def settle(orphan: _Orphan) -> bool | None:
            if orphan.session.get("status") not in JOB_DRIVEN_STATUSES:
                return False
            session_id = str(orphan.session["id"])
            job = _run_job_of(orphan) or {}
            if job.get("status") == JobStatus.CANCELLED:
                message = str(job.get("error") or "Job cancelled.")
                await self.sessions.update(
                    session_id, lambda current: orphan.unchanged(current) and cancel_session(current, message)
                )
                return None
            message = str(job.get("error") or "Job failed.") if job.get("status") == JobStatus.FAILED else lost
            await self.pipeline.mark_session_failed(
                session_id, AppError(message, status_code=503, retryable=False), only_if=orphan.unchanged
            )
            return None

        return await self._settle_orphans(
            "a run",
            lambda entry: str(entry.get("status") or "") in JOB_DRIVEN_STATUSES,
            STATUS_OWNING_TASK_TYPES,
            settle,
            untouched_for_seconds,
        )

    async def reconcile_orphaned_media(self, *, untouched_for_seconds: int | None = None) -> list[str]:
        """End the media preparation of sessions whose ``prepare_media`` job is gone.

        ``prepare_media`` does not own ``session.status``, so the session sweep
        never sees it: ``files.video.media`` would stay ``queued``/``running``,
        a spinner and a progress bar nothing will ever finish. Marked failed,
        the workspace offers its "Try again" button. A purged video or a session
        with no ``media`` projects ``media: null`` and is skipped.
        """
        return await self._settle_orphaned_records(
            TaskType.PREPARE_MEDIA,
            lambda entry: (entry.get("media") or {}).get("status") in PENDING_MEDIA_STATUSES,
            _media_job_of,
            untouched_for_seconds,
        )

    async def reconcile_orphaned_exports(self, *, untouched_for_seconds: int | None = None) -> list[str]:
        """End the ``clipExport`` record of a session whose export job is gone:
        while it is live the editor's Export button stays disabled."""
        return await self._settle_orphaned_records(
            TaskType.EXPORT_CLIPS,
            lambda entry: str(entry.get("clipExportStatus") or "") in LIVE_CLIP_EXPORT_STATUSES,
            _export_job_of,
            untouched_for_seconds,
        )

    async def _settle_orphaned_records(
        self,
        task_type: TaskType,
        claims: Callable[[dict[str, Any]], bool],
        job_of: Callable[[_Orphan], dict[str, Any] | None],
        untouched_for_seconds: int | None,
    ) -> list[str]:
        """``reconcile_orphans`` for the record a self-reporting task keeps."""
        lost = INTERRUPTED_MESSAGE if untouched_for_seconds is None else STOPPED_MESSAGE

        async def settle(orphan: _Orphan) -> bool | None:
            session_id = str(orphan.session["id"])
            job = job_of(orphan) or {}
            if job.get("status") == JobStatus.FAILED:
                message = str(job.get("error") or "Job failed.")
                return await self._end_failed_task_record(
                    session_id, task_type, message, str(job["id"]), only_if=orphan.unchanged
                )
            message = task_cancelled_message(task_type) if job.get("status") == JobStatus.CANCELLED else lost
            return await self._abandon_task_record(session_id, task_type, message, only_if=orphan.unchanged)

        return await self._settle_orphans(
            f"{task_type.value} work", claims, frozenset({task_type}), settle, untouched_for_seconds
        )

    async def _settle_orphans(
        self,
        claimed: str,
        claims: Callable[[dict[str, Any]], bool],
        task_types: Collection[str],
        settle: Callable[[_Orphan], Awaitable[bool | None]],
        untouched_for_seconds: int | None,
    ) -> list[str]:
        """Hand ``settle`` each listed session that ``claims`` work no job of
        ``task_types`` is doing; the ids of those it did not refuse.

        The sessions are read before the jobs: upload recovery resumes an
        interrupted assembly beside the boot sweep, and its commit queues the
        run's job in the same transaction that moves the session to ``queued``.
        A session seen in flight therefore has its job in the read that
        follows; the other order fails a run that is about to start.
        """
        claiming = [str(entry["id"]) for entry in await self.sessions.list_sessions() if entry.get("id") and claims(entry)]
        worked_on = await self.repository.in_progress_session_ids(task_types)
        settled: list[str] = []
        for session_id in claiming:
            if session_id in worked_on:
                continue
            try:
                orphan = await self._judge(session_id, task_types, untouched_for_seconds)
                if orphan is None or await settle(orphan) is False:
                    continue
            except FileNotFoundError:
                continue
            except Exception:
                logger.warning("Could not settle session %s; the next sweep tries again.", session_id, exc_info=True)
                continue
            settled.append(session_id)
        if settled:
            logger.warning(
                "%d session(s) claimed %s with no job left to do it and were settled: %s",
                len(settled),
                claimed,
                ", ".join(settled),
            )
        return settled

    async def _judge(
        self, session_id: str, task_types: Collection[str], untouched_for_seconds: int | None
    ) -> _Orphan | None:
        """One suspect as it is now, or None when something may still move it.

        A job's row counts as well as the session: a long step writes nothing
        to the session, so one that ended a moment ago may have a session
        nobody has written for an hour and a runner about to settle it.
        """
        session = await self.sessions.read(session_id)
        jobs = [job for job in await self.repository.list_for_session(session_id) if job["taskType"] in task_types]
        if any(job["status"] in IN_PROGRESS_JOB_STATUSES for job in jobs):
            return None
        if untouched_for_seconds is not None:
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=untouched_for_seconds)
            for written in (session.get(LOADED_VERSION_KEY), *(job["updatedAt"] for job in jobs)):
                moment = parse_iso(written)
                if moment is None or moment >= cutoff:
                    return None
        return _Orphan(session, jobs)

    async def _abandon_task_record(
        self,
        session_id: str,
        task_type: str,
        message: str,
        *,
        job_id: str | None = None,
        only_if: SessionPredicate | None = None,
    ) -> bool:
        """End a self-reporting task's record as failed (see ``JobTaskSpec.abandon``).
        Best effort: a session deleted meanwhile, or a write that keeps losing
        its race, is logged and must not stop startup or a job's own failure path."""
        abandon = task_abandon(task_type)
        if abandon is None:
            return False
        end = abandon(message, job_id=job_id)
        try:
            await self.sessions.update(
                session_id, end if only_if is None else lambda current: only_if(current) and end(current)
            )
        except Exception:
            logger.warning("Could not end the %s record of session %s.", task_type, session_id, exc_info=True)
            return False
        return True

    async def _end_failed_task_record(
        self,
        session_id: str,
        task_type: str,
        message: str,
        job_id: str,
        *,
        only_if: SessionPredicate | None = None,
    ) -> None:
        """A self-reporting task's job failed for good: end its record and, for
        a task that announces its failures (``JobTaskSpec.on_final_failure``),
        say so — once, here, because only the queue knows no retry follows.
        Best effort, like ``_abandon_task_record``: the job's own failure path
        must not be stopped by it."""
        on_final_failure = task_final_failure(task_type)
        if on_final_failure is None:
            await self._abandon_task_record(session_id, task_type, message, job_id=job_id, only_if=only_if)
            return
        try:
            await on_final_failure(self.pipeline, self.clips, session_id, message, job_id, only_if=only_if)
        except Exception:
            logger.warning("Could not record the failure of %s for session %s.", task_type, session_id, exc_info=True)

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def create_waiting_job(
        self,
        session_id: str,
        task_type: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        async with self.repository.database.unit_of_work(), self._enqueue_lock:
            existing = await self.repository.find_active(session_id, task_type)
            if existing:
                return existing
            job = {
                "id": str(uuid4()),
                "sessionId": session_id,
                "taskType": task_type,
                "status": JobStatus.WAITING_FOR_UPLOAD,
                "attempts": 0,
                "maxAttempts": self._default_max_attempts(),
                "createdAt": utc_now_iso(),
                "queuedAt": None,
                "startedAt": None,
                "endedAt": None,
                "error": None,
                "payload": payload or {},
            }
            await self.repository.write(job)
        await self.repository.append_event(str(job["id"]), "created", "Waiting for upload.", {"sessionId": session_id})
        return job

    async def enqueue(
        self,
        session_id: str,
        task_type: str,
        payload: dict[str, Any] | None = None,
        *,
        auto_start: bool = True,
        handoff_from: TaskType | None = None,
    ) -> dict[str, Any]:
        """Queue ``task_type`` for a session, or return the active job that is.

        ``handoff_from`` is for the one job that may enqueue its own successor:
        a running ``stitch_recording`` occupies its session, and the work it
        hands the session on to would otherwise be refused by that very
        occupancy. Only that task type is excused; every other occupant still
        refuses.
        """
        async with self.repository.database.unit_of_work(), self._enqueue_lock:
            existing = await self.repository.find_active(session_id, task_type)
            if existing and str(existing.get("status")) in IN_PROGRESS_JOB_STATUSES:
                return existing
            # The backstop under every admission check: whichever request loses
            # a race to the same session is refused here, before its job exists.
            if occupies_session(task_type):
                await self.ensure_session_unoccupied(session_id, handoff_from=handoff_from)

            job = existing or {
                "id": str(uuid4()),
                "sessionId": session_id,
                "taskType": task_type,
                "attempts": 0,
                "maxAttempts": self._default_max_attempts(),
                "createdAt": utc_now_iso(),
                "startedAt": None,
                "endedAt": None,
                "error": None,
                "payload": payload or {},
            }
            job["status"] = JobStatus.QUEUED
            job["queuedAt"] = utc_now_iso()
            job["startedAt"] = None
            job["endedAt"] = None
            job["error"] = None
            if payload is not None:
                job["payload"] = payload
            await self.repository.write(job)
        job_id = str(job["id"])
        logger.info(
            "Job queued: %s (%s) for session %s via %s backend%s.",
            job_id,
            task_type,
            session_id,
            self.settings.job_queue_backend,
            " — dispatching now" if auto_start else " — awaiting start",
            extra=log_context(session_id, "job_enqueue", job_id=job_id, task_type=task_type),
        )
        await self.repository.append_event(job_id, JobStatus.QUEUED, f"{task_type} queued", {"sessionId": session_id})
        await self.events.publish(session_id, "status", {"code": JobStatus.QUEUED, "message": f"{task_type} queued"})
        if auto_start:
            await self._dispatch(job)
        return job

    async def ensure_session_unoccupied(self, session_id: str, *, handoff_from: TaskType | None = None) -> None:
        """Refuse (409) while a job that occupies the session is queued or running.

        ``handoff_from`` excuses that one task type (see ``enqueue``).

        The job rows are the authority, not ``session.status``: an
        ``export_clips`` job never moves the status, and a Re-run admitted
        under one used to wipe the export's record out from under it. See
        ``app.services.job_tasks`` for which task types occupy a session.
        """
        occupying = OCCUPYING_TASK_TYPES - {handoff_from} if handoff_from else OCCUPYING_TASK_TYPES
        blocking = await self.repository.find_in_progress(session_id, occupying)
        if blocking is not None:
            raise AppError(session_busy_message(str(blocking.get("taskType"))), status_code=409)

    async def has_job_in_progress(self, session_id: str) -> bool:
        """Whether a job of any task type, a side task included, is queued or
        running for the session. Stricter than ``ensure_session_unoccupied``: a
        ``prepare_media`` job occupies nothing but still reads the source video."""
        return await self.repository.find_in_progress(session_id, JOB_TASK_TYPES) is not None

    async def rerun(self, job_id: str) -> dict[str, Any]:
        # The repository strips the old dispatch metadata inside the same
        # transaction that requeues the row, so there is no second write here
        # for a concurrent claim to be undone by.
        job = await self.repository.rerun(job_id, occupying_task_types=OCCUPYING_TASK_TYPES)
        session_id = str(job.get("sessionId"))
        await self.repository.append_event(job_id, "rerun", "Job manually requeued.", {"sessionId": session_id})
        await self._sync_session_job(job)
        await self.events.publish(
            session_id,
            "status",
            {"code": JobStatus.QUEUED, "message": f"{job.get('taskType')} requeued"},
        )
        await self._dispatch(job)
        return job

    async def list_jobs(self, session_id: str | None = None) -> list[dict[str, Any]]:
        if session_id:
            return await self.repository.list_for_session(session_id)
        return await self.repository.read_all()

    async def list_jobs_page(self, *, limit: int = 200, cursor: str | None = None) -> dict[str, Any]:
        """The unscoped job list, newest first, keyset-paginated like the
        session index (``SessionService.list_page``).

        A session's own jobs (``list_jobs(session_id)``) stay unbounded — a
        handful of retries and task types, never worth paging — but this list
        has no such ceiling: it grows for the life of the deployment. Same
        page contract as sessions: ``limit`` is 1-200, ``cursor`` is opaque and
        comes back as ``nextCursor`` for the next page, and both raise
        ``ValueError`` on anything malformed rather than silently clamping.
        """
        if not 1 <= limit <= 200:
            raise ValueError("Job limit must be between 1 and 200.")
        try:
            after = decode_page_cursor(cursor)
        except ValueError as error:
            raise ValueError("Invalid job cursor.") from error
        rows = await self.repository.read_page(limit=limit + 1, after=after)
        has_more = len(rows) > limit
        page = rows[:limit]
        next_cursor = encode_page_cursor(page[-1]["createdAt"], page[-1]["id"]) if has_more else None
        return {"jobs": page, "nextCursor": next_cursor}

    async def read(self, job_id: str) -> dict[str, Any]:
        return await self.repository.read(job_id)

    async def start_job(self, job: dict[str, Any]) -> None:
        await self._dispatch(job)

    async def cancel(self, job_id: str, reason: str = JobStatus.CANCELLED) -> dict[str, Any]:
        job = await self.repository.read(job_id)
        if str(job.get("status")) in TERMINAL_JOB_STATUSES:
            return job
        job = await self.repository.mark_cancelled(job_id, reason)
        task = self._tasks.pop(str(job_id), None)
        if task:
            task.cancel()
        await self._cancel_hatchet_run(job)
        await self.repository.append_event(job_id, JobStatus.CANCELLED, reason, {"sessionId": job.get("sessionId")})
        await self.events.publish(str(job.get("sessionId")), "status", {"code": JobStatus.CANCELLED, "message": reason})
        await self._sync_session_job(job)
        if not queue_owns_session_status(str(job.get("taskType"))):
            task_type = str(job.get("taskType"))
            await self._abandon_task_record(
                str(job.get("sessionId")), task_type, task_cancelled_message(task_type), job_id=str(job_id)
            )
        return job

    async def _cancel_hatchet_run(self, job: dict[str, Any]) -> None:
        """Best-effort engine-side abort of a job's dispatched Hatchet run.

        Marking the row ``cancelled`` (or deleting it in ``purge_session``)
        only stops the *local* bookkeeping — it never told the Hatchet engine
        the step run it dispatched should stop. Left alone, that run keeps
        executing or retrying with no DB row to report back to: a retry
        eventually calls ``prepare_hatchet_retry_attempt`` for a job id that no
        longer exists. This is a best-effort abort — a transport error here is
        logged and recorded, never raised, because the row is already
        cancelled and the caller (often a session purge) must proceed either
        way; the other half of this race is that ``process_job`` treats a
        missing job row as "already gone" rather than crashing.
        """
        if self.settings.job_queue_backend != "hatchet":
            return
        payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
        hatchet_meta = payload.get(DISPATCH_PAYLOAD_KEY) if isinstance(payload.get(DISPATCH_PAYLOAD_KEY), dict) else {}
        run_id = hatchet_meta.get("runId") or payload.get(LEGACY_DISPATCH_RUN_ID_KEY)
        if not run_id:
            return
        job_id = str(job.get("id"))
        try:
            from app.queue.hatchet_tasks import hatchet

            await hatchet.runs.aio_cancel(str(run_id))
            logger.info("Cancelled Hatchet run %s for job %s.", run_id, job_id)
        except Exception as error:
            logger.warning(
                "Failed to cancel Hatchet run %s for job %s: %s. The engine-side run may keep executing.",
                run_id,
                job_id,
                error,
            )
            await self.repository.append_event(
                job_id,
                "hatchet_cancel_failed",
                f"Could not cancel Hatchet run {run_id}: {error}",
                {"sessionId": job.get("sessionId"), "hatchetRunId": run_id},
            )

    async def purge_session(self, session_id: str) -> int:
        """Cancel any in-flight job for a session and delete all of its job
        rows. Cancel first so the local worker task stops touching the session
        that is about to be deleted."""
        jobs = await self.repository.list_for_session(session_id)
        for job in jobs:
            job_id = str(job.get("id"))
            if str(job.get("status")) in ACTIVE_JOB_STATUSES:
                try:
                    await self.cancel(job_id, "Session deleted.")
                except Exception:
                    logger.warning(
                        "Failed to cancel job %s while purging session %s.",
                        job_id,
                        session_id,
                        extra=log_context(session_id, "session_purge"),
                    )
            task = self._tasks.pop(job_id, None)
            if task:
                task.cancel()
        return await self.repository.delete_for_session(session_id)

    def public_job(self, job: dict[str, Any] | None) -> dict[str, Any] | None:
        if not job:
            return None
        return {
            "id": job.get("id"),
            "sessionId": job.get("sessionId"),
            "taskType": job.get("taskType"),
            "status": job.get("status"),
            "attempts": job.get("attempts"),
            "maxAttempts": job.get("maxAttempts"),
            "createdAt": job.get("createdAt"),
            "queuedAt": job.get("queuedAt"),
            "startedAt": job.get("startedAt"),
            "endedAt": job.get("endedAt"),
            "requeuedAt": job.get("requeuedAt"),
            "error": job.get("error"),
        }

    def _default_max_attempts(self) -> int:
        if self.settings.job_queue_backend == "hatchet":
            return max(1, self.settings.hatchet_job_retries + 1)
        return 3

    def _lane_semaphore(self, lane: JobLane) -> asyncio.Semaphore:
        """The slots of one lane, created on first use inside the running loop."""
        semaphore = self._lane_semaphores.get(lane)
        if semaphore is None:
            size = self.settings.media_job_concurrency if lane == JobLane.MEDIA else self.settings.job_worker_concurrency
            semaphore = self._lane_semaphores[lane] = asyncio.Semaphore(max(1, size))
        return semaphore

    async def run_job(
        self, job_id: str, *, raise_on_error: bool = False, lane: JobLane = JobLane.MAIN
    ) -> JobRunResult:
        async with self._lane_semaphore(lane):
            return await self._execute_job(job_id, raise_on_error=raise_on_error)

    async def prepare_hatchet_retry_attempt(self, job_id: str, retry_count: int) -> bool:
        """Ready a job row for its next Hatchet-driven attempt.

        Returns ``False`` when the row is gone — the session was deleted, or
        ``purge_session``/``rerun`` cleared it — out from under a run Hatchet
        already had in flight. A cancel attempts to abort that run engine-side
        (see ``_cancel_hatchet_run``), but the abort is best-effort and a
        scheduled retry can still land after the row is deleted. That used to
        surface as an unhandled ``FileNotFoundError`` crashing the Hatchet
        task; the caller (``process_job``) now reads ``False`` as "nothing left
        to do" and stops without running the job or raising.

        A ``running`` row is requeued only when its heartbeat is stale (see
        ``JobRepository.prepare_retry_attempt``), even one this same process is
        executing; a duplicate run's retry therefore leaves a live run's row
        alone.
        """
        if retry_count <= 0:
            return True
        try:
            job = await self.repository.prepare_retry_attempt(
                job_id,
                f"Preparing Hatchet retry attempt {retry_count}.",
                stale_after_seconds=self.settings.job_stale_running_timeout_seconds,
            )
        except FileNotFoundError:
            logger.info(
                "Job %s no longer exists; skipping Hatchet retry attempt %d.",
                job_id,
                retry_count,
            )
            return False
        if str(job.get("status")) != JobStatus.QUEUED:
            # A live run holds the row (or it is terminal / out of attempts):
            # nothing was requeued, so there is no retry to announce. The claim
            # that follows decides what this run does.
            logger.info(
                "Job %s is %s; Hatchet retry attempt %d left it as it was.",
                job_id,
                job.get("status"),
                retry_count,
            )
            return True
        await self.repository.append_event(
            job_id,
            "retry_prepared",
            f"Prepared Hatchet retry attempt {retry_count}.",
            {"sessionId": job.get("sessionId"), "retryCount": retry_count},
        )
        await self._sync_session_job(job)
        return True

    async def redispatch_stale_hatchet_jobs(self) -> None:
        """Dispatch queued jobs that Hatchet never received, and re-dispatch ones
        whose dispatch went stale.

        Runs both at worker startup and on an interval (see the worker lifespan),
        so that a job which failed to dispatch at enqueue time (e.g. the API
        process's Hatchet client was unavailable) is still picked up continuously
        — not only after a restart.

        Two cases are handled, both scoped to ``queued`` jobs only:
          * **undispatched** — no Hatchet metadata at all (never dispatched, or
            metadata cleared after a server-side failure).
          * **stale** — ``dispatchedAt`` older than
            ``hatchet_job_schedule_timeout_minutes``; the metadata is cleared so
            the idempotency guard in ``_dispatch_hatchet`` does not skip it.

        Both are safe to repeat: ``_dispatch_hatchet`` skips jobs that already
        carry fresh metadata, and ``claim_queued`` atomically no-ops a job that a
        worker has meanwhile started, so a duplicate dispatch cannot double-run.
        The stale branch clears metadata through ``clear_dispatch_if_queued``,
        whose predicate re-checks ``queued`` at write time: the run this scan's
        snapshot called stale may legitimately have claimed the row since, and
        that claim (and the metadata naming its run) must be left alone.
        """
        if self.settings.job_queue_backend != "hatchet":
            return

        timeout_minutes = self.settings.hatchet_job_schedule_timeout_minutes
        stale_cutoff = datetime.now(timezone.utc) - timedelta(minutes=timeout_minutes)

        # Only queued jobs can be (re)dispatched — avoids scanning the full job
        # history on every interval.
        queued_jobs = await self.repository.list_queued()
        stale: list[dict[str, Any]] = []
        for job in queued_jobs:
            payload = job.get("payload") or {}
            hatchet_meta = payload.get(DISPATCH_PAYLOAD_KEY) if isinstance(payload.get(DISPATCH_PAYLOAD_KEY), dict) else {}
            dispatched_at_str = hatchet_meta.get("dispatchedAt")
            if not dispatched_at_str:
                continue
            dispatched_at = parse_iso(dispatched_at_str)
            if dispatched_at is not None and dispatched_at < stale_cutoff:
                stale.append(job)

        undispatched = [j for j in queued_jobs if not (j.get("payload") or {}).get(DISPATCH_PAYLOAD_KEY)]
        if undispatched:
            logger.info(
                "Hatchet recovery: dispatching %d queued job(s) with no Hatchet metadata.",
                len(undispatched),
            )
            for job in undispatched:
                await self._dispatch(job)
                logger.info("Dispatched pending job %s to Hatchet.", str(job["id"]))

        if not stale:
            return

        logger.warning(
            "Hatchet recovery: %d queued job(s) have stale Hatchet dispatches "
            "(older than %d minutes). Re-dispatching.",
            len(stale),
            timeout_minutes,
        )

        for job in stale:
            job_id = str(job["id"])
            old_run_id = ((job.get("payload") or {}).get(DISPATCH_PAYLOAD_KEY) or {}).get("runId")
            cleared = await self.repository.clear_dispatch_if_queued(job_id)
            if cleared is None:
                logger.info(
                    "Stale job %s was claimed or finished before its dispatch could be cleared; leaving it.",
                    job_id,
                )
                continue
            await self.repository.append_event(
                job_id,
                "redispatch_stale",
                f"Stale Hatchet dispatch (runId={old_run_id}) cleared. Re-dispatching.",
            )
            await self._dispatch(cleared)
            logger.info("Stale job %s re-dispatched to Hatchet.", job_id)

    async def _dispatch(self, job: dict[str, Any]) -> None:
        backend = self.settings.job_queue_backend
        if backend == "local":
            self._schedule_local(job)
            return
        if backend == "hatchet":
            await self._dispatch_hatchet(job)
            return
        await self.repository.append_event(
            str(job["id"]),
            "dispatch_skipped",
            f"Unsupported JOB_QUEUE_BACKEND={backend}; job remains queued.",
        )

    def _has_live_task(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        return task is not None and not task.done()

    def _schedule_local(self, job: dict[str, Any]) -> None:
        if not self.settings.local_job_auto_start:
            return
        if str(job.get("status")) != JobStatus.QUEUED:
            return
        job_id = str(job["id"])
        if self._has_live_task(job_id):
            return
        upcoming_attempt = int(job.get("attempts") or 0) + 1
        try:
            self._tasks[job_id] = asyncio.create_task(
                self._run_local(job_id, upcoming_attempt, task_lane(str(job.get("taskType"))))
            )
        except RuntimeError:
            return

    async def _dispatch_hatchet(self, job: dict[str, Any]) -> None:
        job_id = str(job["id"])
        payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
        hatchet_meta = payload.get(DISPATCH_PAYLOAD_KEY) if isinstance(payload.get(DISPATCH_PAYLOAD_KEY), dict) else {}
        if hatchet_meta.get("dispatchedAt") or hatchet_meta.get("runId") or payload.get(LEGACY_DISPATCH_RUN_ID_KEY):
            await self.repository.append_event(
                job_id,
                "dispatch_skipped",
                "Queued job already has Hatchet dispatch metadata; skipping duplicate dispatch.",
                {"hatchet": hatchet_meta or {"runId": payload.get(LEGACY_DISPATCH_RUN_ID_KEY)}},
            )
            return
        try:
            from app.queue.hatchet_tasks import enqueue_process_job

            run_ref = await enqueue_process_job(job_id)
            run_id = self._hatchet_run_id(run_ref)
            # The engine has the run by now, and so may a worker have the row:
            # ``enqueue_process_job`` returns once the run is accepted, and a
            # worker can claim it in the same instant. ``job`` is the
            # pre-dispatch snapshot, so it is never written back whole — only
            # the dispatch metadata is recorded, on whatever the row now says.
            recorded = await self.repository.record_dispatch(
                job_id,
                {"runId": run_id, "dispatchedAt": utc_now_iso(), "task": "osce-process-job"},
            )
            if recorded is None:
                # Purged between the engine accepting the run and this write.
                # The run itself finds no row on claim and stops quietly
                # (see ``_execute_job``); nothing left to record it against.
                logger.info(
                    "Job %s was deleted while being dispatched to Hatchet (runId=%s); nothing to record.",
                    job_id,
                    run_id,
                )
                return
            await self.repository.append_event(
                job_id,
                "dispatched",
                "Job dispatched to Hatchet.",
                {"hatchetRunId": run_id},
            )
            logger.info("Job %s dispatched to Hatchet (runId=%s).", job_id, run_id)
        except Exception as error:
            logger.error(
                "Failed to dispatch job %s to Hatchet: %s — job remains queued.",
                job_id,
                error,
            )
            await self.repository.append_event(
                job_id, "dispatch_failed", str(error) or "Hatchet dispatch failed."
            )
            await self.events.publish(
                str(job.get("sessionId")),
                "status",
                {
                    "code": JobStatus.QUEUED,
                    "message": "Job is queued but could not be dispatched to Hatchet.",
                },
            )

    @staticmethod
    def _hatchet_run_id(run_ref: Any) -> str | None:
        for attribute in ("workflow_run_id", "workflowRunId", "run_id", "runId", "id"):
            value = getattr(run_ref, attribute, None)
            if value:
                return str(value)
        return None

    async def _run_local(self, job_id: str, attempt: int = 1, lane: JobLane = JobLane.MAIN) -> None:
        """Execute a job in-process, retrying transient failures.

        The retry loop lives in the runner rather than in ``_execute_job``
        because re-running a job is a scheduling concern: Hatchet applies its
        own retry policy, so only the local backend re-runs here. Looping also
        sidesteps the ``_tasks`` in-flight guard in ``_schedule_local``, which
        would silently drop a re-dispatch issued from inside this very task.
        """
        try:
            current_attempt = attempt
            # A cancellation is delivered once, and an error raised while the
            # run unwinds can replace it, so the runner asks before every claim.
            while not _being_cancelled():
                backoff_seconds = compute_retry_backoff_seconds(current_attempt)
                if backoff_seconds > 0:
                    logger.info(
                        "Delaying local retry of job %s by %.3fs.",
                        job_id,
                        backoff_seconds,
                        extra=log_context(job_id, "job_retry_backoff", attempt=current_attempt),
                    )
                    await asyncio.sleep(backoff_seconds)
                try:
                    result = await self.run_job(job_id, lane=lane)
                except Exception:
                    # _execute_job already turns every failure it recognises
                    # into a JobRunResult; reaching here means something raised
                    # from outside that path entirely (e.g. a DB error inside
                    # claim_queued itself, or after the next attempt was
                    # queued). The row may still be queued with only this task
                    # to run it, so ask again: the claim ends the loop when the
                    # row is not. One left running is the stale-job reaper's.
                    logger.exception(
                        "Unhandled error running job %s; trying to claim it again.",
                        job_id,
                        extra=log_context(job_id, "job_run_unhandled_error"),
                    )
                    current_attempt += 1
                    continue
                if not self._arm_local_retry(result):
                    return
                current_attempt += 1
        finally:
            # A cancelled task may still be ending when its job's rerun already
            # has a task of its own under this id.
            if self._tasks.get(job_id) is asyncio.current_task():
                del self._tasks[job_id]

    def _local_retry_available(self, job: dict[str, Any], error: Exception) -> bool:
        """Whether the local runner will re-run this just-failed job.

        A pure predicate with no side effects: ``_execute_job`` consults it to
        choose between queueing the next attempt (``requeue_failed_run``) and
        recording the failure as final.
        """
        if self.settings.job_queue_backend != "local":
            return False
        if not self.settings.local_job_auto_start:
            return False
        if not is_retryable_failure(error):
            return False
        return int(job.get("attempts") or 0) < int(job.get("maxAttempts") or 1)

    @staticmethod
    def _arm_local_retry(result: JobRunResult) -> bool:
        """Whether the local runner should execute this job again.

        ``_execute_job`` already put a retryable failure back to ``queued`` in
        the same write that ended the attempt (``requeue_failed_run``), so a
        retry is pending exactly when the result carries an error and a row
        that is queued. A ``failed`` row is final: no retry follows it.
        """
        return result.failed and result.job is not None and result.job.get("status") == JobStatus.QUEUED

    def _hatchet_retry_available(self, job: dict[str, Any], error: Exception) -> bool:
        """Whether Hatchet will run this just-failed job again. The counterpart
        of ``_local_retry_available`` for the engine that schedules its own
        retries; ``process_job`` raises the error back to it."""
        if self.settings.job_queue_backend != "hatchet":
            return False
        if not is_retryable_failure(error):
            return False
        return int(job.get("attempts") or 0) < int(job.get("maxAttempts") or 1)

    def _skipped_retry_reason(self, job: dict[str, Any], error: Exception, message: str) -> str:
        if not is_retryable_failure(error):
            return f"Permanent failure ({message}); not retrying."
        return (
            f"Retries exhausted after {int(job.get('attempts') or 0)}/{int(job.get('maxAttempts') or 1)} "
            f"attempt(s): {message}"
        )

    async def _announce_retry(self, requeued: dict[str, Any], message: str) -> dict[str, Any]:
        """Record and publish a retry ``_execute_job`` has already queued."""
        job_id = str(requeued["id"])
        session_id = str(requeued.get("sessionId"))
        task_type = str(requeued.get("taskType"))
        next_attempt = int(requeued.get("attempts") or 0) + 1
        max_attempts = int(requeued.get("maxAttempts") or 1)
        if self.settings.job_queue_backend == "hatchet":
            # The run Hatchet is about to retry is the one already on record;
            # only its clock restarts, so the redispatch loop does not read a
            # long first attempt as a stale dispatch and hand the same job to a
            # second run.
            payload = requeued.get("payload") if isinstance(requeued.get("payload"), dict) else {}
            dispatch = payload.get(DISPATCH_PAYLOAD_KEY)
            if isinstance(dispatch, dict) and dispatch:
                refreshed = await self.repository.record_dispatch(job_id, {**dispatch, "dispatchedAt": utc_now_iso()})
                if refreshed is not None:
                    requeued = refreshed
        logger.info(
            "Retrying job %s (attempt %d/%d) after failure: %s",
            job_id,
            next_attempt,
            max_attempts,
            message,
            extra=log_context(session_id, "job_retry", job_id=job_id, task_type=task_type, attempt=next_attempt),
        )
        await self.repository.append_event(
            job_id,
            "retry_scheduled",
            f"Attempt {next_attempt}/{max_attempts} scheduled after failure: {message}",
            {"sessionId": session_id, "attempt": next_attempt},
        )
        await self._sync_session_job(requeued)
        await self.events.publish(
            session_id,
            "status",
            {
                "code": JobStatus.QUEUED,
                "message": f"{task_type} failed; retry {next_attempt}/{max_attempts} queued.",
            },
        )
        return requeued

    async def _execute_job(self, job_id: str, *, raise_on_error: bool = False) -> JobRunResult:
        try:
            claim = await self.repository.claim_queued(job_id, self._worker_id)
        except FileNotFoundError:
            # Row was purged (session deleted, or rerun cleared it) between
            # dispatch and claim. Nothing left to run, and nothing to raise —
            # a purge already cancels the Hatchet-side run on a best-effort
            # basis, but a scheduled retry can still slip in after the delete.
            logger.info("Job %s no longer exists; nothing to execute.", job_id)
            return JobRunResult()
        if claim.exhausted:
            # The row just went terminal without ever running. The session it
            # belongs to is still waiting on it and nothing else will ever touch
            # it, so this is the moment it has to be failed — otherwise it is a
            # zombie: un-openable, un-rerunnable, only deletable.
            failed = claim.job
            message = str(failed.get("error") or "Maximum retry attempts reached.")
            exhausted_session = str(failed.get("sessionId"))
            exhausted_type = str(failed.get("taskType") or "")
            await self.repository.append_event(
                job_id, "exhausted", message, {"sessionId": exhausted_session, "attempts": failed.get("attempts")}
            )
            await self._sync_session_job(failed)
            error = AppError(message, status_code=500, retryable=False)
            if queue_owns_session_status(exhausted_type):
                await self._fail_session(exhausted_session, error, message, task_type=exhausted_type)
            else:
                await self._end_failed_task_record(exhausted_session, exhausted_type, message, job_id)
            if raise_on_error:
                raise FinalJobFailure(message) from error
            return JobRunResult(job=failed, error=error)
        if claim.held:
            # A second engine run for a job the live one already owns (an
            # overlapping redispatch, a rerun of a queued row). Raising would
            # have Hatchet retry, and the retry's requeue is how a duplicate
            # used to take the row off its live worker; the holder owns the
            # job, so this run simply has nothing to do.
            logger.info(
                "Job %s is running under %s; this duplicate run stands down.",
                job_id,
                claim.job.get("lockedBy"),
                extra=log_context(str(claim.job.get("sessionId")), "job_claim_held", job_id=job_id),
            )
            return JobRunResult()
        if not claim.claimed:
            if raise_on_error:
                status = str(claim.job.get("status") or "")
                if status in FINISHED_JOB_STATUSES:
                    return JobRunResult()
                raise RuntimeError(f"Job {job_id} could not be claimed for execution (status={status or 'unknown'}).")
            return JobRunResult()
        job = claim.job
        # Owner writes (heartbeat, finish, interruption requeue) present this
        # claim's lease, never the process's worker id: another run in this
        # same process holds a different lease, so it cannot act as the owner.
        lease = claim.lease

        session_id = str(job.get("sessionId"))
        task_type = str(job.get("taskType"))
        job_context = log_context(session_id, "job_execution", job_id=job_id, task_type=task_type)
        # Refreshes jobs.locked_at while this job is genuinely still running,
        # so the periodic reaper can tell "still working, just slow" apart
        # from "the task that claimed this died" (see _heartbeat_loop).
        heartbeat_task = asyncio.create_task(self._heartbeat_loop(job_id, lease))
        self._live_leases.add(lease)
        try:
            if self.pipeline is None or self.clips is None:
                raise RuntimeError("Job handlers are not bound.")

            logger.info("Job running: %s", task_type, extra=job_context)
            await self.repository.append_event(job_id, JobStatus.RUNNING, f"{task_type} running", {"workerId": self._worker_id})
            await self._sync_session_job(job)
            await self.events.publish(session_id, "status", {"code": JobStatus.RUNNING, "message": f"{task_type} running"})

            # Source fixup (a path rewrite on local storage, a checksum-verified
            # download on a bucket) is applied through ``update`` so the write
            # cannot clobber a rename or a status the API committed meanwhile.
            prepared = await self.storage.prepare_session_sources(await self.sessions.read(session_id))
            await self.sessions.update(session_id, lambda current: adopt_source_paths(current, prepared))

            spec = get_task_spec(task_type)
            payload = job.get("payload") if isinstance(job.get("payload"), dict) else {}
            await spec.run(self.pipeline, self.clips, session_id, payload)

            finished = await self.repository.mark_succeeded(job_id, lease=lease)
            if finished is None:
                # Cancelled, or requeued and claimed by another run, while this
                # one executed: the outcome was not recorded, so nothing is
                # announced and the session is left to the row's real owner.
                logger.warning("Job %s finished but this worker no longer owns it.", job_id, extra=job_context)
                return JobRunResult()
            logger.info("Job succeeded: %s", task_type, extra=job_context)
            await self.repository.append_event(job_id, JobStatus.SUCCEEDED, f"{task_type} succeeded", {"sessionId": session_id})
            await self._sync_session_job(finished)
            await self.events.publish(session_id, "status", {"code": JobStatus.SUCCEEDED, "message": f"{task_type} succeeded"})
            return JobRunResult(job=finished)
        except asyncio.CancelledError:
            try:
                requeued = await self.repository.requeue_interrupted_job(
                    job_id,
                    "Worker task was cancelled before completion.",
                    lease=lease,
                )
                if requeued.get("status") == JobStatus.QUEUED:
                    await self.repository.append_event(
                        job_id,
                        "interrupted",
                        "Worker task was cancelled; job returned to queued state.",
                        {"sessionId": session_id},
                    )
                    await self._sync_session_job(requeued)
                    await self.events.publish(
                        session_id,
                        "status",
                        {"code": JobStatus.QUEUED, "message": f"{task_type} was interrupted and requeued."},
                    )
            except Exception:
                # The caller must see the cancellation, not this error. A row
                # left running is requeued by the next startup or the reaper.
                logger.warning(
                    "Could not record that job %s was interrupted.", job_id, exc_info=True, extra=job_context
                )
            raise
        except Exception as error:
            message = self._exception_message(error, "Job failed.")
            logger.error("Job failed: %s (%s)", task_type, message, extra=job_context)
            # The retry decision is made *before* the outcome is written, so a
            # failure that will be retried goes ``running -> queued`` in one
            # fenced write and is never visible as ``failed``. Between
            # attempts the job stays active: the session is not failed, no
            # failure notification goes out, a Re-run is refused as
            # in-flight, and no other run can take a ``failed`` row back.
            retry = (
                self._hatchet_retry_available(job, error)
                if raise_on_error
                else self._local_retry_available(job, error)
            )
            if retry:
                requeued = await self.repository.requeue_failed_run(job_id, message, lease=lease)
                if requeued is None:
                    logger.warning(
                        "Job %s failed but this worker no longer owns it: %s", job_id, message, extra=job_context
                    )
                    return JobRunResult()
                await self.repository.append_event(job_id, JobStatus.FAILED, message, {"sessionId": session_id})
                requeued = await self._announce_retry(requeued, message)
                if raise_on_error:
                    raise
                return JobRunResult(job=requeued, error=error)
            failed = await self.repository.mark_failed(job_id, message, lease=lease)
            if failed is None:
                logger.warning("Job %s failed but this worker no longer owns it: %s", job_id, message, extra=job_context)
                return JobRunResult()
            await self.repository.append_event(job_id, JobStatus.FAILED, message, {"sessionId": session_id})
            await self.repository.append_event(
                job_id, "retry_skipped", self._skipped_retry_reason(failed, error, message), {"sessionId": session_id}
            )
            await self._sync_session_job(failed)
            if queue_owns_session_status(task_type):
                await self._fail_session(session_id, error, message, task_type=task_type)
            else:
                await self._end_failed_task_record(session_id, task_type, message, job_id)
            if raise_on_error:
                raise FinalJobFailure(message) from error
            return JobRunResult(job=failed, error=error)
        finally:
            self._live_leases.discard(lease)
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task

    async def _heartbeat_loop(self, job_id: str, lease: str) -> None:
        """Keep ``jobs.locked_at`` fresh for as long as the run holding
        ``lease`` is actually executing ``job_id``.

        Cancelled from ``_execute_job``'s ``finally`` the moment the job
        finishes, fails, or this task is itself cancelled — so a stale
        ``locked_at`` can only mean the heartbeat stopped being renewed,
        which happens only when nothing is running this job any more.
        A DB hiccup here is not this loop's problem to solve: it is logged
        and retried on the next tick, and the periodic reaper is the
        backstop if the database stays unreachable long enough for the
        heartbeat to actually go stale.
        """
        while not _being_cancelled():
            await asyncio.sleep(self.settings.job_heartbeat_interval_seconds)
            try:
                await self.repository.touch_heartbeat(job_id, lease)
            except Exception:
                logger.warning(
                    "Heartbeat failed for job %s; the stale-job reaper will recover it if this "
                    "persists.",
                    job_id,
                    exc_info=True,
                )

    async def reap_stale_jobs(self) -> list[str]:
        """Requeue every ``running`` job whose heartbeat has gone stale.

        A stale heartbeat (see :meth:`_heartbeat_loop`) is the signal that
        whatever claimed this job is no longer executing it — an unhandled
        exception outside the paths ``_execute_job`` recognises (a DB error
        inside ``claim_queued`` itself, or inside ``mark_failed``), or the
        process that claimed it is simply gone. Without this, such a job sits
        at ``running`` forever: ``recover_interrupted_jobs`` only runs at API
        startup on the ``local`` backend, and nothing today revisits a
        Hatchet-backend job stuck this way at all.

        A run this very process is executing is never reaped, however old its
        heartbeat looks: it is late (the host slept, the database was away),
        not dead, and requeueing it would run the job a second time while
        fencing off the outcome of the first.

        Reuses ``requeue_interrupted_job`` — the same primitive startup
        recovery and a cancelled task both already use — then, regardless of
        backend, clears any stale Hatchet dispatch metadata and redispatches
        immediately, the same pop-then-dispatch sequence :meth:`rerun` and
        the stale-dispatch branch of :meth:`redispatch_stale_hatchet_jobs`
        already perform. Dispatching immediately (rather than leaving that
        loop to notice on its own schedule) matters because its own staleness
        check measures time since *dispatch*, not since the heartbeat went
        quiet, and could otherwise sit on an already-orphaned row for up to
        ``hatchet_job_schedule_timeout_minutes``.
        """
        stale = await self.repository.list_stale_running(self.settings.job_stale_running_timeout_seconds)
        reaped: list[str] = []
        for job in stale:
            if job.get("lockedBy") in self._live_leases:
                continue
            job_id = str(job["id"])
            session_id = str(job.get("sessionId"))
            task_type = str(job.get("taskType"))
            reason = (
                f"No heartbeat for over {self.settings.job_stale_running_timeout_seconds}s; "
                "assuming the worker that claimed this job is gone."
            )
            # The lease seen in the scan, and the staleness re-judged when the
            # requeue writes: a row re-claimed since holds another lease, and
            # one whose heartbeat landed since is alive, so either is left alone.
            requeued = await self.repository.requeue_interrupted_job(
                job_id,
                reason,
                lease=job.get("lockedBy"),
                stale_after_seconds=self.settings.job_stale_running_timeout_seconds,
            )
            if requeued.get("status") != JobStatus.QUEUED:
                # Finished, cancelled, or reclaimed by a live worker between
                # the scan and this requeue attempt — nothing to reap.
                continue
            if (requeued.get("payload") or {}).get(DISPATCH_PAYLOAD_KEY) is not None:
                # Predicated on the row still being queued: a worker that
                # claims it between the requeue above and this strip owns it
                # now, and its metadata names the run actually executing it.
                cleared = await self.repository.clear_dispatch_if_queued(job_id)
                if cleared is None:
                    continue
                requeued = cleared
            await self.repository.append_event(
                job_id,
                "reaped_stale",
                reason,
                {"sessionId": session_id},
            )
            await self._sync_session_job(requeued)
            await self.events.publish(
                session_id,
                "status",
                {"code": JobStatus.QUEUED, "message": f"{task_type} was orphaned and has been requeued."},
            )
            logger.warning(
                "Reaped stale job %s (session %s): %s",
                job_id,
                session_id,
                reason,
                extra=log_context(session_id, "job_reaped_stale", job_id=job_id, task_type=task_type),
            )
            await self._dispatch(requeued)
            reaped.append(job_id)
        return reaped

    async def start_stranded_jobs(self) -> list[str]:
        """Start ``queued`` jobs that nothing in this process is going to run.

        Local backend only (Hatchet's rows are ``redispatch_stale_hatchet_jobs``'s).
        A row loses its runner when an error lands between the write that queued
        it and its dispatch, or when a join queued its successors and then
        failed for good. Not stranded, and left alone: a job with a task here
        (waiting for a slot, or sleeping out its backoff), one written too
        recently to tell from an upload about to call ``start_job``, and the
        successors of a join still in progress, which starts them itself.
        Starting a row twice is harmless: the claim admits one run.
        """
        if self.settings.job_queue_backend != "local" or not self.settings.local_job_auto_start:
            return []
        queued = await self.repository.list_queued(
            untouched_for_seconds=self.settings.job_stale_running_timeout_seconds
        )
        joining = await self.repository.in_progress_session_ids({TaskType.STITCH_RECORDING})
        started: list[str] = []
        for job in queued:
            job_id = str(job["id"])
            if self._has_live_task(job_id):
                continue
            if job["taskType"] != TaskType.STITCH_RECORDING and job["sessionId"] in joining:
                continue
            logger.warning("Job %s was queued with nothing to run it; starting it.", job_id)
            self._schedule_local(job)
            started.append(job_id)
        return started

    async def stale_job_reaper_loop(self) -> None:
        """Periodic companion to the startup recovery above.

        Template: ``hatchet_worker._redispatch_loop`` — sleep first, catch
        and log per iteration rather than let one bad scan end the loop,
        no ``CancelledError`` handler so shutdown (``BackgroundTaskRegistry
        .cancel_all()``) cancels it cleanly out of ``asyncio.sleep``.
        """
        interval = self.settings.job_reaper_interval_seconds
        settle_orphans = partial(
            self.reconcile_orphans, untouched_for_seconds=self.settings.job_stale_running_timeout_seconds
        )
        while not _being_cancelled():
            await asyncio.sleep(interval)
            for scan in (self.reap_stale_jobs, self.start_stranded_jobs, settle_orphans):
                try:
                    await scan()
                except Exception:
                    logger.exception("Stale-job reaper scan failed; will retry on the next interval.")

    async def _fail_session(
        self, session_id: str, error: Exception, message: str, *, task_type: str | None = None
    ) -> None:
        """Put a session into its terminal failed state for a failed job.

        Not when ``task_type`` already handed the session on (``JobTaskSpec.handed_on``):
        its successors own the session, and one of them may be queued. A read
        is enough to judge that, because handing on is one-way — once the
        session says so, no later write makes it untrue.
        """
        if task_type is not None and await self._has_handed_on(session_id, task_type):
            logger.warning(
                "Job %s of session %s failed after handing the session on; the session is left to its successors: %s",
                task_type,
                session_id,
                message,
                extra=log_context(session_id, "job_failure"),
            )
            return
        if self.pipeline is not None:
            await self.pipeline.mark_session_failed(session_id, error)
            return
        await self.sessions.update(session_id, lambda session: fail_session(session, message))
        await self.events.publish(session_id, "status", {"code": JobStatus.FAILED, "message": message})

    async def _has_handed_on(self, session_id: str, task_type: str) -> bool:
        try:
            return task_handed_on(task_type, await self.sessions.read(session_id))
        except FileNotFoundError:
            return False

    async def _sync_session_job(self, job: dict[str, Any]) -> None:
        """Mirror the job row onto its session — through ``update``, because the
        pipeline in this or another process may be writing the same document.

        For a task that owns the session's status, ``running``, ``queued`` and
        ``cancelled`` are decided by the queue alone and mirrored here.
        ``succeeded`` is the handler's to write (it knows what the run
        produced) and ``failed`` is ``_fail_session``'s (it knows whether a
        retry is pending).
        """
        task_type = str(job.get("taskType") or "")
        if not queue_mirrors_session_job(task_type):
            # A side task (see app.services.job_tasks) reports on its own record
            # and must not displace the job the session card describes.
            return
        session_id = str(job.get("sessionId"))
        public_job = self.public_job(job)
        owns_status = queue_owns_session_status(task_type)
        job_status = str(job.get("status") or "")

        def mutate(session: dict[str, Any]) -> Any:
            current_job_id = (session.get("job") or {}).get("id")
            if task_handed_on(task_type, session):
                # The job handed the session on (``stitch_recording``): its
                # retry or rerun only keeps its own record current, and never
                # moves the status its successors own.
                if current_job_id != public_job["id"]:
                    return False
                session["job"] = public_job
                return None
            if job_status == JobStatus.CANCELLED and current_job_id not in (None, public_job["id"]):
                # A newer run owns the session now; the old job's cancellation
                # must neither displace its record nor end it.
                return False
            session["job"] = public_job
            if not owns_status:
                # The handler reports its own progress (see app.services.job_tasks).
                # Overwriting status here would eject a user from a session they
                # are actively working in.
                return None
            if job_status == JobStatus.RUNNING:
                session["status"] = SessionStatus.PROCESSING
                session["error"] = None
            elif job_status == JobStatus.QUEUED and session.get("status") != SessionStatus.COMPLETED:
                session["status"] = SessionStatus.QUEUED
                session["error"] = None
            elif job_status == JobStatus.CANCELLED:
                cancel_session(session, str(job.get("error") or "Job cancelled."))
            return None

        try:
            await self.sessions.update(session_id, mutate)
        except FileNotFoundError:
            return
        except Exception:
            logger.warning(
                "Could not mirror job %s onto session %s.",
                job.get("id"),
                session_id,
                exc_info=True,
                extra=log_context(session_id, "job_session_sync"),
            )

    _exception_message = staticmethod(exception_message)
