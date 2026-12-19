"""Join a session's ordered recordings into the one video it is marked from —
the ``stitch_recording`` job.

An upload of several recordings that were originally one commits each as its
own object (``files.videoParts``, in join order) and queues this job instead of
the processing job. The job joins them (``MediaPipeline.join_recordings``: a
stream copy when every part was encoded alike, a re-encode otherwise), publishes
the result as a new committed object and then hands the session on exactly as
the upload's assembly does for one recording (``queue_follow_on_jobs``): from
here on it is an ordinary upload, ``files.videoParts`` is gone and ``files.video`` is
the joined file.

**Two writes, so a crash is only ever finished, never joined again.**

* (a) one transaction queues the successors and makes the joined video the
  session's own — ``files.video`` with its ``stitch`` record, the step
  completed, the status and ``job`` of the hand-off. Either all of it lands or
  none does: successors never wait in the queue for a video the session does
  not have yet, and a joined object (a) did not record is deleted at once.
* the part objects are deleted, then (b) ``files.videoParts`` is removed.

A retry that finds ``files.video.stitch`` therefore only finishes the cleanup
and starts the successors (a) queued, and never joins or queues again. The
successors are started last, after both writes, as the upload's assembly does.
From (a) on the queue no longer speaks for this job on the session
(``JobTaskSpec.handed_on``), so its retries cannot take the session back.
"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.logging_utils import log_context
from app.core.utils import utc_now_iso
from app.database.orm import OrmDatabase
from app.domain.case_study import committed_file_meta
from app.domain.enums import PipelineStep, StepStatus, TaskType
from app.domain.jobs import JobStatus
from app.domain.session_lifecycle import record_progress, set_step_state
from app.domain.sessions import join_recorded, task_type_for_workflow
from app.domain.stitching import join_offsets
from app.pipeline.media import MediaPipeline
from app.repositories.video_repository import VideoRepository
from app.services.ingest_followon import FollowOnJobs, queue_follow_on_jobs
from app.services.job_queue_service import JobQueueService
from app.services.session_service import SessionMutator, SessionService
from app.storage import ObjectStorage

logger = logging.getLogger(__name__)

NO_RECORDINGS_MESSAGE = "This session has no recordings to join. Upload them again."
# The share of the step's bar a reading may reach before the join is published.
MAX_JOIN_PROGRESS = 99.0


class ProgressThrottle:
    """Writes the join's progress to the session, sparingly.

    Every write is a session write and wakes the change feed in every open tab,
    so a reading is written only when ``interval_seconds`` have passed since the
    last write *and* it moved by a whole percent. A reading that arrives while a
    write is in flight is dropped, not queued.
    """

    def __init__(
        self,
        write: Callable[[float], Awaitable[None]],
        *,
        interval_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._write = write
        self._interval = max(0.0, float(interval_seconds))
        self._clock = clock
        self._written: float | None = None
        self._written_at = 0.0
        self._writing = False

    async def __call__(self, fraction: float) -> None:
        percent = round(min(max(fraction * 100.0, 0.0), MAX_JOIN_PROGRESS))
        if self._writing or percent == self._written:
            return
        if self._written is not None and self._clock() - self._written_at < self._interval:
            return
        self._writing = True
        try:
            await self._write(percent)
            self._written, self._written_at = percent, self._clock()
        finally:
            self._writing = False


def _step_mutator(status: StepStatus, **kwargs: Any) -> SessionMutator:
    now = utc_now_iso()

    def mutate(current: dict[str, Any]) -> Any:
        set_step_state(current, PipelineStep.STITCHING, status, now=now, **kwargs)
        return None

    return mutate


class RecordingStitcher:
    def __init__(
        self,
        settings: Settings,
        sessions: SessionService,
        storage: ObjectStorage,
        media: MediaPipeline,
        videos: VideoRepository,
        jobs: JobQueueService,
        database: OrmDatabase,
    ) -> None:
        self.settings = settings
        self.database = database
        self.sessions = sessions
        self.storage = storage
        self.media = media
        self.videos = videos
        self.jobs = jobs

    async def stitch_session(self, session_id: str, payload: dict[str, Any]) -> None:
        session = await self.sessions.read(session_id)
        files = session.get("files") or {}
        parts = list(files.get("videoParts") or [])
        if join_recorded(session):
            # The join is already the session's video and (a) queued its
            # successors; only (b) and starting them are left. With (b) done
            # too, nothing is: the successors were started after it.
            if parts:
                await self._release_parts(session_id, parts)
                await self._start_queued_successors(session)
            return
        if not parts:
            raise AppError(NO_RECORDINGS_MESSAGE, status_code=422)

        work_dir = self.settings.paths.output_stitch_dir / session_id
        try:
            follow_on = await self._join_and_adopt(session, payload, parts, work_dir)
        except Exception as error:
            await self._mark_step_failed(session_id, error)
            raise
        finally:
            await asyncio.to_thread(shutil.rmtree, work_dir, True)
        # Outside the try: the step is completed by now, and a failure here is
        # a retry that finishes the cleanup, not a failed join.
        await self._release_parts(session_id, parts)
        for job in follow_on.to_start:
            await self.jobs.start_job(job)

    async def _start_queued_successors(self, session: dict[str, Any]) -> None:
        """Start the jobs (a) queued and nobody has started yet. Read from the
        job rows rather than queued again: a successor that already ran must
        not be requeued, which would run the session a second time."""
        successors = {TaskType.PREPARE_MEDIA, task_type_for_workflow(session.get("workflow"))}
        for job in await self.jobs.list_jobs(str(session["id"])):
            if job.get("taskType") in successors and job.get("status") == JobStatus.QUEUED:
                await self.jobs.start_job(job)

    async def _join_and_adopt(
        self, session: dict[str, Any], payload: dict[str, Any], parts: list[dict[str, Any]], work_dir: Path,
    ) -> FollowOnJobs:
        """Join the parts, publish the result and make it the session's video (a)."""
        session_id = str(session["id"])
        await self.sessions.update(
            session_id, _step_mutator(StepStatus.RUNNING, metadata={"partCount": len(parts)})
        )
        paths = [await self._materialize(index, part) for index, part in enumerate(parts, start=1)]
        facts = [
            await self.media.probe_part_facts(path, name=part.get("originalName") or None)
            for path, part in zip(paths, parts, strict=True)
        ]

        # A leftover from a run a hard kill interrupted is never adopted.
        await asyncio.to_thread(shutil.rmtree, work_dir, True)
        await asyncio.to_thread(work_dir.mkdir, parents=True)
        joined = await self.media.join_recordings(
            paths, facts, work_dir, on_progress=self._progress_writer(session_id)
        )

        offsets = join_offsets([fact.duration_seconds for fact in facts])
        stitch = {
            "method": joined.method,
            "reasons": list(joined.reasons),
            "stitchedAt": utc_now_iso(),
            "parts": [
                {
                    "originalName": part.get("originalName"),
                    "sizeBytes": part.get("sizeBytes"),
                    "durationSeconds": fact.duration_seconds,
                    "offsetSeconds": offset,
                }
                for part, fact, offset in zip(parts, facts, offsets, strict=True)
            ],
        }
        safe_name = f"joined{joined.path.suffix}"
        original_name = f"{Path(str(parts[0].get('originalName') or 'recording')).stem} (joined){joined.path.suffix}"
        ref = await self.storage.store_object(
            session_id=session_id,
            kind="video",
            safe_name=safe_name,
            source_path=joined.path,
            mime_type=mimetypes.guess_type(safe_name)[0] or "application/octet-stream",
        )
        video = committed_file_meta(original_name=original_name, safe_name=safe_name, storage_ref=ref)
        video["stitch"] = stitch
        try:
            # (a): the successors and the session's new video, in one transaction.
            async with self.database.unit_of_work():
                await self.videos.save(session_id, ref, original_name=original_name, safe_name=safe_name)
                follow_on = await self._queue_follow_on(session, payload)
                await self.sessions.update(
                    session_id,
                    self._adopt_joined_video(
                        video, follow_on, {"method": joined.method, "partCount": len(parts)},
                    ),
                )
        except BaseException:
            # Nothing records the object (a) would have adopted (a session
            # deleted meanwhile, a cancel, a lost write), so nothing else would
            # ever delete it.
            await self._discard_unrecorded(session_id, ref)
            raise
        return follow_on

    async def _discard_unrecorded(self, session_id: str, ref: dict[str, Any]) -> None:
        try:
            await self.storage.delete_committed_object(ref)
        except Exception:
            logger.warning(
                "Could not delete the joined video of session %s that was never recorded on it.",
                session_id,
                exc_info=True,
                extra=log_context(session_id, PipelineStep.STITCHING),
            )

    async def _materialize(self, position: int, part: dict[str, Any]) -> Path:
        name = part.get("originalName") or part.get("fileName") or f"part {position}"
        ref = part.get("storageRef")
        if not ref:
            raise AppError(f"Recording {position} ({name}) was never stored. Upload the recordings again.", 422)
        try:
            return await self.storage.materialize(ref)
        except AppError as error:
            raise AppError(
                f"Recording {position} ({name}) is missing from storage. Upload the recordings again.", 422
            ) from error

    def _progress_writer(self, session_id: str) -> ProgressThrottle:
        async def write(percent: float) -> None:
            await self.sessions.update(
                session_id,
                lambda current: record_progress(current, PipelineStep.STITCHING, percent, tracked_step=True),
            )

        return ProgressThrottle(write, interval_seconds=self.settings.media_progress_write_interval_seconds)

    async def _queue_follow_on(self, session: dict[str, Any], payload: dict[str, Any]) -> FollowOnJobs:
        upload_id = str((session.get("upload") or {}).get("id") or payload.get("uploadId") or "")
        return await queue_follow_on_jobs(
            self.jobs,
            str(session["id"]),
            upload_id=upload_id,
            workflow=session.get("workflow"),
            should_process=bool(payload.get("autoProcess", True)),
            handoff_from=TaskType.STITCH_RECORDING,
        )

    @staticmethod
    def _adopt_joined_video(
        video: dict[str, Any], follow_on: FollowOnJobs, step_metadata: dict[str, Any]
    ) -> SessionMutator:
        """(a): the joined video becomes the session's own, with the hand-off."""
        now = utc_now_iso()

        def mutate(current: dict[str, Any]) -> Any:
            current.setdefault("files", {})["video"] = video
            follow_on.apply(current, video)
            set_step_state(
                current, PipelineStep.STITCHING, StepStatus.COMPLETED, now=now, metadata=step_metadata
            )
            return None

        return mutate

    async def _release_parts(self, session_id: str, parts: list[dict[str, Any]]) -> None:
        """The part objects, then (b) ``files.videoParts``."""
        for part in parts:
            if part.get("storageRef"):
                await self.storage.delete_committed_object(part["storageRef"])

        def drop_parts(current: dict[str, Any]) -> Any:
            files = current.get("files") or {}
            if not join_recorded(current) or "videoParts" not in files:
                return False
            del files["videoParts"]
            return None

        await self.sessions.update(session_id, drop_parts)

    async def _mark_step_failed(self, session_id: str, error: Exception) -> None:
        try:
            await self.sessions.update(session_id, _step_mutator(StepStatus.FAILED, error=error))
        except Exception:
            logger.warning(
                "Could not record the failed join on session %s.",
                session_id,
                exc_info=True,
                extra=log_context(session_id, PipelineStep.STITCHING),
            )
