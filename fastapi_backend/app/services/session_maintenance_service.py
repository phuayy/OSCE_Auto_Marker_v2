from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.logging_utils import log_context
from app.core.utils import utc_now_iso
from app.domain.case_study import case_study_for_child
from app.domain.communication_rubric_choice import SESSION_KEY as COMMUNICATION_RUBRIC_KEY
from app.domain.communication_rubric_choice import communication_rubric_for_child
from app.domain.enums import ClipKind, OutputKey, PipelineStep, RescoreCode, ScoringBranch, TaskType
from app.domain.outputs import OUTPUT_SPECS
from app.domain.session_lifecycle import sync_current_step
from app.domain.sessions import (
    IN_FLIGHT_STATUSES,
    awaiting_join,
    SessionStatus,
    ensure_source_video_kept,
    existing_file,
    session_clips,
    session_video_path,
    source_video,
    source_video_in_use,
    task_type_for_workflow,
)
from app.repositories.notification_repository import NotificationRepository
from app.repositories.video_repository import VideoRepository
from app.services.assessment_service import AssessmentService
from app.services.job_queue_service import JobQueueService
from app.services.rubric_service import RubricVersionNotFound
from app.services.media_preparation import mark_media_queued, release_media_queued
from app.services.session_service import SessionMutator, SessionService
from app.services.session_artifacts import SessionArtifacts

# `app.storage` is intentionally not imported here for typing: the storage
# service's own module is another agent's concurrent work, and this file only
# ever calls the one method on the `ObjectStorage` protocol its docstring
# promises (`delete_committed_object`). Duck-typed via `Any` so this file
# never fails to import while that lands.

logger = logging.getLogger(__name__)

# Output artifacts whose files are owned by the session and safe to remove on
# delete/rerun. Deliberately excludes the case study (a shared, ref-counted
# rubric asset) and the source video (handled separately: a clip child's
# "video" is the parent's exported clip, not the child's to delete).
#
# Not everything a run leaves behind is named on the session: each scorer also
# writes a crash-checkpoint sidecar beside its output, and a panel writes a
# whole directory. Both are removed alongside these; see ``_delete_artifacts``.
_OUTPUT_ARTIFACT_KEYS = (
    "audio",
    "whisperxJson",
    "transcript",
    "subtitle",
    "subtitleTrack",
    "audioProfessionalism",
    "communicationScores",
    "scores",
)

# The output each re-scorable branch writes. Everything else about a branch (its
# pipeline step) is read from ``OUTPUT_SPECS``, which is the pipeline's own table.
_BRANCH_OUTPUT_KEYS = {
    ScoringBranch.CONTENT: OutputKey.SCORES,
    ScoringBranch.COMMUNICATION: OutputKey.COMMUNICATION_SCORES,
}


@dataclass(frozen=True)
class _VideoClaim:
    """One session's video, claimed by a retention purge."""

    session_id: str
    video: dict[str, Any]  # the record as claimed: what the purge deletes
    clip_files: tuple[str, ...]  # the files its clip list names (a recording's only)
    inherited: bool  # claimed by an earlier, interrupted purge: never released


class _VideoInUse(Exception):
    """Something may be reading a video the purge wanted: try again next sweep."""


def _mark_video_purged(claimed_at: str, completed_at: str) -> SessionMutator:
    """Record a finished purge: no file fields left on the video or on any clip
    (the clip list itself, its labels and ranges, is kept)."""

    def mark(current: dict[str, Any]) -> Any:
        files = current.get("files")
        video = files.get("video") if isinstance(files, dict) else None
        if not isinstance(video, dict) or video.get("purgeCompletedAt"):
            return False
        video.update({"absolutePath": None, "url": None, "playback": None, "poster": None})
        video["purgedAt"] = video.get("purgedAt") or claimed_at
        video["purgeCompletedAt"] = completed_at
        for clip in session_clips(current):
            if isinstance(clip, dict):
                clip["absolutePath"] = None
                clip["url"] = None
        return None

    return mark


class SessionInFlightError(AppError):
    """409: the session is already queued or running, so nothing may claim it."""

    def __init__(self) -> None:
        super().__init__("This session is already being processed.", status_code=409)


class RescoreRefused(AppError):
    """A re-score the session cannot take, with the stable ``code`` a batch
    reports for it (see :class:`RescoreCode`)."""

    def __init__(self, message: str, code: RescoreCode, status_code: int = 409) -> None:
        super().__init__(message, status_code=status_code, retryable=False)
        self.code = code


def _inherit_marking_inputs(
    child: dict[str, Any], recording: dict[str, Any] | None, *, case_study: bool, rubric: bool,
) -> None:
    """Copy the recording's current case study and/or communication rubric
    choice onto its clip child, as a re-assessment of the clip does
    (``ClipService._resume_clip_child``), so a swap or a "Change" on the
    recording reaches the clip's next marking. Only the inputs of the branches
    about to be marked are copied: a sheet that is kept stays beside the input it
    was marked against. No recording (deleted meanwhile): the child keeps its copy."""
    if recording is None or not child.get("parentSessionId"):
        return
    if case_study:
        parent_case_study = (recording.get("files") or {}).get("caseStudy")
        if isinstance(parent_case_study, dict) and parent_case_study:
            child.setdefault("files", {})["caseStudy"] = case_study_for_child(parent_case_study)
    if rubric:
        child[COMMUNICATION_RUBRIC_KEY] = communication_rubric_for_child(recording)


class SessionMaintenanceService:
    """Tear down a session (and its children) across every store, and re-run a
    session's scoring in place under the same id.

    Deletes span two databases (ORM + raw-SQL jobs) and the filesystem, so they
    cannot be one atomic transaction. Jobs are cancelled first (so a live local
    worker stops writing the about-to-be-removed session), DB rows are removed
    before files. Every DB step is REQUIRED, not best-effort: a step that fails
    stops that session's teardown before any file is touched and the failure
    propagates out of ``delete_session``, so a session is never reported
    deleted while a row of it (or a job still writing it) survives, and its
    files are never removed out from under a row that still exists. Because
    every repository delete used here is a no-op on an already-missing row,
    the whole operation is idempotent: a retry after a failure picks up
    exactly where it stopped rather than erroring on what the first attempt
    already finished. Artifact removal (files, then — for a top-level
    session's video — the committed object storage) stays best-effort and
    runs only once every DB step for that session has succeeded.
    """

    def __init__(
        self,
        settings: Settings,
        sessions: SessionService,
        assessments: AssessmentService,
        jobs: JobQueueService,
        notifications: NotificationRepository,
        videos: VideoRepository,
        *,
        storage: Any | None = None,
        rubrics: Any | None = None,
    ) -> None:
        self.settings = settings
        self.sessions = sessions
        self.assessments = assessments
        self.jobs = jobs
        self.notifications = notifications
        self.videos = videos
        # Keyword-only, default None: existing direct-construction call sites
        # (and this module's own tests that pass ``None`` for every other
        # collaborator too) keep working with object-storage deletion simply
        # skipped, the same way a caller with no storage backend configured
        # would see it.
        self.storage = storage
        # The upload service, attached by the container (it is built later).
        self.uploads: Any | None = None
        # The communication rubric versions a re-score may re-pin a session to
        # (``RubricService.version_choice``). Optional for the same reason.
        self.rubrics = rubrics

    async def delete_session(self, session_id: str) -> dict[str, Any]:
        """Delete a session and every child clip-assessment session, wiping all
        associated database rows (sessions, assessments + results + criteria,
        the student they name, jobs, notifications, source videos) and
        on-disk artifacts."""
        target = await self.sessions.read(session_id)  # raises FileNotFoundError -> 404
        child_ids = await self.sessions.repository.list_child_ids(session_id)
        # Delete children first, parent last — after the children are gone the
        # parent has nothing dangling referring back to it.
        deleted: list[str] = []
        for child_id in child_ids:
            await self._delete_one(child_id, session=None)
            deleted.append(child_id)
        await self._delete_one(session_id, session=target)
        deleted.append(session_id)
        logger.info(
            "Deleted session %s and %d child session(s).",
            session_id,
            len(child_ids),
            extra=log_context(session_id, "session_delete"),
        )
        return {"deletedSessionIds": deleted}

    async def _delete_one(self, session_id: str, session: dict[str, Any] | None) -> None:
        # Load the payload (for file paths) before the row is gone, unless the
        # caller already handed it to us.
        if session is None:
            try:
                session = await self.sessions.read(session_id)
            except FileNotFoundError:
                session = None

        # Every step here is required, in this order: jobs first (so a live
        # local worker stops writing the row before anything else moves), the
        # session row with its marks last (so a crash after some rows are gone
        # still leaves something for a retry to find and finish). The first failure raises
        # straight out of this method — see ``_required`` — before artifact
        # removal runs, so a DB failure never leaves a visible session whose
        # files are already gone.
        delete_failure_message = "Session deletion did not complete; nothing more was removed. Try again."
        await self._required(
            "purge jobs", session_id, self.jobs.purge_session(session_id),
            failure_message=delete_failure_message, stage="session_delete",
        )
        await self._required(
            "delete notifications", session_id, self.notifications.delete_for_session(session_id),
            failure_message=delete_failure_message, stage="session_delete",
        )
        await self._required(
            "delete source video row", session_id, self.videos.delete_for_session(session_id),
            failure_message=delete_failure_message, stage="session_delete",
        )
        # Read while the upload row still exists: it goes with the session row.
        uploads = await self.uploads.uncommitted_uploads(session_id) if self.uploads else []
        deleted: dict[str, Any] = {}

        async def delete_row() -> None:
            # One transaction, the session row first: a run storing its marks at
            # this moment holds that row, so its marks are either deleted here
            # with the student they name or refused.
            async with self.assessments.repository.database.unit_of_work():
                document = await self.sessions.repository.delete(session_id)
                await self.assessments.delete_session_results(session_id)
                await self.assessments.repository.delete_student_of(document or {"id": session_id})
            if isinstance(document, dict):
                deleted.update(document)

        await self._required(
            "delete session row", session_id, delete_row(),
            failure_message=delete_failure_message, stage="session_delete",
        )

        # The document as the delete removed it: an upload assembling while
        # this ran may have committed the session's video after ``session``
        # was read, and only this copy names it.
        session = deleted or session
        if session is not None:
            self._delete_artifacts(session)
            await self._best_effort_delete_committed_video(session)
        for upload in uploads:
            await self.uploads.discard_deleted_upload(upload)

    # ------------------------------------------------------------------
    # Video retention
    #
    # A student's assessment record — transcript, scores, feedback — is text
    # this deployment has every reason to keep. The video it was scored from
    # is what fills a disk (storage/output/ growth) and carries a face and a
    # voice, so it is the one artifact worth deleting on a schedule rather
    # than only on an explicit delete/rerun. See session_video_retention_days
    # in core/config.py for the policy and how to disable it.
    # ------------------------------------------------------------------

    async def run_video_retention_sweep(self) -> int:
        """Purge every top-level session's stored video past the configured
        retention window, in one bounded batch.

        Bounded rather than exhaustive: a backlog larger than one batch (a
        fresh enable against years of old sessions) is worked down one sweep
        at a time rather than holding up the caller — startup, or the
        periodic loop (``core.tasks.periodic_loop``) — until every candidate
        is done. Each purge is independent and best-effort, so one failure
        (a locked file, a session deleted mid-sweep) never stops the rest.
        """
        retention_days = self.settings.session_video_retention_days
        if retention_days <= 0:
            return 0
        cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
        candidates = await self.sessions.repository.list_video_retention_candidates(cutoff)
        purged = 0
        for session_id in candidates:
            try:
                if await self.purge_expired_video(session_id):
                    purged += 1
            except Exception:
                logger.warning(
                    "Video-retention purge failed for session %s; will retry on the next sweep.",
                    session_id,
                    exc_info=True,
                    extra=log_context(session_id, "session_video_retention"),
                )
        if purged:
            logger.info(
                "Video-retention sweep purged %d session video(s) older than %d day(s).",
                purged,
                retention_days,
            )
        return purged

    async def purge_expired_video(self, session_id: str) -> bool:
        """Delete one top-level session's stored footage, leaving its
        transcript, scores and every other artifact untouched.

        A recording's footage is its upload (with the playable copy and poster
        made from it) and, for a long recording, every clip cut from it: the
        whole ``clips/<session>/`` directory, superseded plans and re-cuts
        included. A clip child's video *is* one of those clips, so the purge
        claims the child's video record too, the same way it claims the
        upload. Nothing deletes a clip that a child record still names as a
        live video, and every path that would queue work on a claimed video
        refuses it (``ensure_source_video_kept``).

        Admitted the way a run is (``_admit``): one ``sessions.update``
        mutator per record claims its video by writing ``purgedAt`` — only
        when ``source_video_in_use`` is false, in the same write — before
        anything is deleted. The job rows are checked after the claims,
        because they are the authority on side tasks the session records no
        longer show (an export's retry waiting out its backoff). If the
        recording or any of its clip children is busy, every claim this call
        made is released and the next sweep tries again.

        Idempotent and safe to call speculatively: a session with no video on
        disk, one already purged, one in use, or a clip-assessment child
        (purged only through its recording) is a no-op that returns
        ``False``. A claim left by an interrupted purge (``purgedAt`` set,
        ``purgeCompletedAt`` not) is finished, never undone.
        """
        claimed_at = utc_now_iso()
        unjoined = await self._purge_unjoined_parts(session_id, claimed_at)
        if unjoined is not None:
            return unjoined
        try:
            recording = await self._claim_video(session_id, claimed_at, parent_id=None)
        except _VideoInUse:
            return False
        if recording is None:
            return False
        claims = [recording]
        try:
            for child_id in await self.sessions.list_child_ids(session_id):
                child = await self._claim_video(child_id, claimed_at, parent_id=session_id)
                if child is not None:
                    claims.append(child)
            for claim in claims:
                if await self.jobs.has_job_in_progress(claim.session_id):
                    raise _VideoInUse()
            # The committed object in object storage under STORAGE_BACKEND=gcs
            # (or any other backend ``ObjectStorage.delete_committed_object``
            # is wired for) goes first and its exception propagates: a failure
            # stops the purge before any local file goes, and the sweep
            # retries on its next run.
            storage_ref = recording.video.get("storageRef")
            if self.storage is not None and isinstance(storage_ref, dict):
                await self.storage.delete_committed_object(storage_ref)
        except _VideoInUse:
            await self._release_video_claims(claims, claimed_at)
            return False
        except Exception:
            await self._release_video_claims(claims, claimed_at)
            raise

        for claim in claims:
            self._unlink(claim.video.get("absolutePath"))
            for clip_file in claim.clip_files:
                self._unlink(clip_file)
            # The browser playback copy and the poster frame are the same
            # footage; retention covers them.
            for derived_key in ("playback", "poster"):
                derived = claim.video.get(derived_key)
                if isinstance(derived, dict) and derived.get("absolutePath"):
                    self._unlink(derived["absolutePath"])
        # Every clip ever cut from the recording lives under its own clip
        # directory (``MediaPipeline.materialize_clip``). Guarded on the id:
        # an empty one resolves to the clips *root*.
        if SessionArtifacts.valid_id(session_id):
            self._rmtree(self.settings.paths.output_clips_dir / session_id)

        completed_at = utc_now_iso()
        # Children first, the recording last: until the recording is marked
        # complete it is still a sweep candidate, so a crash in between is
        # finished by the next sweep.
        for claim in claims[1:]:
            await self.sessions.update(claim.session_id, _mark_video_purged(claimed_at, completed_at))
        await self.sessions.update(session_id, _mark_video_purged(claimed_at, completed_at))
        logger.info(
            "Purged the video of session %s (and %d clip assessment(s)) under the %d-day video-retention policy.",
            session_id,
            len(claims) - 1,
            self.settings.session_video_retention_days,
            extra=log_context(session_id, "session_video_retention"),
        )
        return True

    async def _purge_unjoined_parts(self, session_id: str, claimed_at: str) -> bool | None:
        """Retention for recordings uploaded to be joined whose join never
        finished: ``files.videoParts`` with no ``files.video``. ``None`` when
        the session has no such parts, so the ordinary purge applies.

        Claimed the way a video is: the job rows first (a join waiting out its
        retry backoff reads the parts), then one write that refuses a session
        in use and marks the parts ``files.videoPartsPurgedAt`` — from which
        point ``awaiting_join`` is false, so nothing can queue a join of them —
        then the objects, then the part records. A crash after the claim is
        finished by the next sweep, whose candidates include any session still
        listing parts.
        """
        session = await self.sessions.read(session_id)
        files = session.get("files") if isinstance(session.get("files"), dict) else {}
        if not files.get("videoParts") or files.get("video"):
            return None
        if not files.get("videoPartsPurgedAt"):
            if source_video_in_use(session) or await self.jobs.has_job_in_progress(session_id):
                return False
            claim: dict[str, Any] = {}

            def claim_parts(current: dict[str, Any]) -> Any:
                if not awaiting_join(current) or source_video_in_use(current):
                    return False
                current["files"]["videoPartsPurgedAt"] = claimed_at
                claim["claimed"] = True
                return None

            await self.sessions.update(session_id, claim_parts)
            if not claim:
                return False

        parts = list(files.get("videoParts") or [])
        if self.storage is not None:
            for part in parts:
                if isinstance(part.get("storageRef"), dict):
                    await self.storage.delete_committed_object(part["storageRef"])

        def drop_parts(current: dict[str, Any]) -> Any:
            current_files = current.get("files") or {}
            if not current_files.get("videoPartsPurgedAt") or "videoParts" not in current_files:
                return False
            del current_files["videoParts"]
            return None

        await self.sessions.update(session_id, drop_parts)
        logger.info(
            "Purged the %d unjoined recording(s) of session %s under the %d-day video-retention policy.",
            len(parts),
            session_id,
            self.settings.session_video_retention_days,
            extra=log_context(session_id, "session_video_retention"),
        )
        return True

    async def _claim_video(
        self, session_id: str, claimed_at: str, *, parent_id: str | None
    ) -> _VideoClaim | None:
        """Claim one session's video for a purge, in one write.

        ``None`` when there is nothing to purge (no video, a purge already
        complete, or not a session of this recording); ``_VideoInUse`` when
        something may be reading it. A claim an interrupted purge left behind
        is returned as ``inherited`` and never released.
        """
        claim: dict[str, Any] = {}

        def claim_video(current: dict[str, Any]) -> Any:
            claim.clear()
            files = current.get("files")
            video = files.get("video") if isinstance(files, dict) else None
            if (current.get("parentSessionId") or None) != parent_id or not isinstance(video, dict):
                return False
            unfinished = bool(video.get("purgedAt")) and not video.get("purgeCompletedAt")
            if not video.get("absolutePath") and not unfinished:
                return False
            if source_video_in_use(current):
                raise _VideoInUse()
            claim["video"] = dict(video)
            claim["clip_files"] = tuple(
                str(clip["absolutePath"])
                for clip in session_clips(current)
                if isinstance(clip, dict) and clip.get("absolutePath")
            )
            if video.get("purgedAt"):
                claim["inherited"] = True
                return False
            video["purgedAt"] = claimed_at
            return None

        await self.sessions.update(session_id, claim_video)
        if "video" not in claim:
            return None
        return _VideoClaim(session_id, claim["video"], claim["clip_files"], bool(claim.get("inherited")))

    async def _release_video_claims(self, claims: list[_VideoClaim], claimed_at: str) -> None:
        for claim in claims:
            if not claim.inherited:
                await self._release_video_claim(claim.session_id, claimed_at)

    async def _release_video_claim(self, session_id: str, claimed_at: str) -> None:
        """Undo a retention claim this call made and did not act on. Guarded on
        the claim still being this call's own, so a finished purge is never
        un-marked."""

        def release(current: dict[str, Any]) -> Any:
            files = current.get("files")
            video = files.get("video") if isinstance(files, dict) else None
            if (
                not isinstance(video, dict)
                or video.get("purgedAt") != claimed_at
                or not video.get("absolutePath")
            ):
                return False
            video.pop("purgedAt", None)
            return None

        await self.sessions.update(session_id, release)

    # ------------------------------------------------------------------
    # Starting work on an existing session
    #
    # Every path that runs the pipeline against a stored session goes through
    # the job queue: ``POST /process``, ``POST /auto-crop`` and re-run. None of
    # them does the work in the request. A handler that awaited transcription
    # held the connection for an hour, and when the process died with it the
    # session stayed ``processing`` with no job row for startup recovery to
    # find: un-openable, un-rerunnable, only deletable.
    # ------------------------------------------------------------------

    async def request_media_preparation(self, session_id: str) -> dict[str, Any]:
        """Queue ``prepare_media`` for a session (see app.services.media_preparation).

        Every upload queues it at assembly; this is for a session uploaded
        before that existed, or one whose copy failed and is worth retrying.
        Idempotent: a session whose job is still queued or running gets that
        job back. Never touches ``session.status`` or ``session.job`` — the
        job runs beside whatever else the session is doing.
        """
        session = await self.sessions.read(session_id)
        if source_video(session) is None:
            raise AppError("This session has no stored video to prepare.", status_code=409, retryable=False)
        session = await self.sessions.update(session_id, mark_media_queued())
        try:
            job = await self.jobs.enqueue(session_id, TaskType.PREPARE_MEDIA, {"requestedAt": utc_now_iso()})
        except Exception:
            # The record says a copy is on its way and no job will make it:
            # release it (guarded, like ClipService._enqueue_export) and let
            # the caller's error stand.
            try:
                await self.sessions.update(
                    session_id, release_media_queued("Could not queue the conversion; try again.")
                )
            except Exception:
                logger.error("Could not release the queued media record of session %s.", session_id, exc_info=True)
            raise
        return {"session": self.sessions.public_session(session), "job": self.jobs.public_job(job)}

    async def start_processing(self, session_id: str) -> dict[str, Any]:
        """Queue the standard pipeline for a session that already has its sources.

        Resumable by design: the pipeline reuses whatever artifacts are already
        on disk, so this is also how a failed run is picked up where it stopped.
        Use :meth:`rerun_session` to score from scratch instead.
        """
        session = await self._ready_to_start(session_id)
        return await self._queue_job(
            session,
            TaskType.PROCESS_SESSION,
            {
                "parentSessionId": session.get("parentSessionId"),
                "clipId": (session.get("clipSource") or {}).get("clipId"),
            },
            stage="session_process",
        )

    async def start_auto_crop(self, session_id: str) -> dict[str, Any]:
        """Queue segmentation (bells or person detection) for a long recording."""
        session = await self._ready_to_start(session_id)
        return await self._queue_job(
            session,
            TaskType.AUTO_CROP,
            {"workflow": session.get("workflow"), "segmentation": session.get("segmentation")},
            stage="session_auto_crop",
        )

    async def _ready_to_start(self, session_id: str, *, needs_video: bool = True) -> dict[str, Any]:
        """The session, once it is safe to queue work on it: not already in
        flight, no other job occupying it (a clip export never moves
        ``status``, so the job rows are asked), and, unless the work reads
        only the transcript (``needs_video=False``), with its source video
        where the job will look for it. A session still awaiting its join has
        no video yet: its run is the join, which checks the parts itself."""
        session = await self.sessions.read(session_id)
        if str(session.get("status") or "").lower() in IN_FLIGHT_STATUSES:
            raise SessionInFlightError()
        await self.jobs.ensure_session_unoccupied(session_id)
        if needs_video and not awaiting_join(session):
            session_video_path(session)
        return session

    @staticmethod
    def _task_type_for(session: dict[str, Any]) -> str:
        """The job that *is* this session's run.

        A long recording's run is segmentation, not the standard pipeline:
        transcribing and scoring a two-hour multi-station tape burns GPU time
        and paid LLM calls to produce one meaningless sheet. Everything else —
        including a clip child, whose video is a single clip and which carries
        no ``workflow`` of its own — is ``process_session``. The parent check is
        explicit so a future create path that copies the parent's payload can
        never turn a child into a segmentation job. ``session_clips`` matches
        the browser's own rule (``workflow === 'long' || videoClips.length``),
        which also covers rows written before ``workflow`` was persisted.
        """
        if session.get("parentSessionId"):
            return TaskType.PROCESS_SESSION
        if awaiting_join(session):
            # Uploaded as several recordings that were never joined: the join
            # is what is re-run, and it hands the session on to the workflow.
            return TaskType.STITCH_RECORDING
        if session_clips(session):
            return TaskType.AUTO_CROP
        return task_type_for_workflow(session.get("workflow"))

    async def _admit(
        self,
        session: dict[str, Any],
        *,
        reset: SessionMutator | None = None,
        needs_video: bool = True,
    ) -> dict[str, Any]:
        """Atomically claim the session for a run: one ``sessions.update``
        mutator that refuses (409) a session already in flight and otherwise
        flips it to ``queued``, applying ``reset`` (a rerun's outputs/pipeline
        reset) in the very same write.

        This is what makes admission exact under a race, not just the cheap
        pre-check in ``_ready_to_start``: ``SessionService.update`` re-reads
        and re-applies the mutator on a conflicting write, so of two
        concurrent admissions, whichever loses the underlying write sees the
        *other's* ``queued`` status on its re-read and raises 409 here instead
        of silently re-queuing (or, for a rerun, re-resetting) a session
        someone else already claimed. Folding the reset into the same mutator
        as the status flip is what keeps a rerun's destructive cleanup (in
        ``rerun_session``, after this call) safe to run unconditionally once
        it returns: nothing can be running the session while it has no job,
        because this write is what makes the job possible.

        ``session`` is the snapshot ``_ready_to_start`` judged. A clip export
        does not move ``status``, so its claim is ``clipExport``: an export
        request writes its plan there before it enqueues its job. If that
        record is no longer the one judged, an export landed between the
        check and this write, and the run is refused rather than reset on
        top of it.
        """
        session_id = str(session["id"])
        judged_export = session.get("clipExport")

        def admit(current: dict[str, Any]) -> Any:
            if str(current.get("status") or "").lower() in IN_FLIGHT_STATUSES:
                raise SessionInFlightError()
            if needs_video:
                ensure_source_video_kept(current)
            if current.get("clipExport") != judged_export:
                raise AppError(
                    "A clip export was started on this session. Wait for it to finish, then try again.",
                    status_code=409,
                )
            current["status"] = SessionStatus.QUEUED
            current["error"] = None
            # The job on record ran an earlier run. This one has none until it
            # is attached, and must not be settled by that one's outcome.
            current["job"] = None
            if reset is not None:
                reset(current)
            return None

        return await self.sessions.update(session_id, admit)

    async def _enqueue_and_attach(
        self,
        session_id: str,
        task_type: str,
        payload: dict[str, Any],
        *,
        stage: str,
    ) -> dict[str, Any]:
        """Enqueue ``task_type`` for a session ``_admit`` has already claimed,
        and attach the job's public record.

        A failed enqueue must not strand the session ``queued`` with no job to
        move it — that reads as "already in flight" to every later start or
        rerun request until ``JobQueueService.reconcile_orphans`` fails it, a
        good while later. On failure this compensates immediately:
        flips the session to ``failed`` itself, guarded on it still being the
        ``queued`` state this call's own admission put it in, so a concurrent
        legitimate writer that has since moved the session on is never
        overwritten by a stale compensation.
        """
        try:
            job = await self.jobs.enqueue(session_id, task_type, payload)
        except Exception as error:
            logger.error(
                "Failed to enqueue %s for session %s; flipping it to failed rather than "
                "leaving it queued with no job able to move it.",
                task_type,
                session_id,
                exc_info=True,
                extra=log_context(session_id, stage, task_type=task_type),
            )

            await self._release_admission(session_id, "Could not queue this session's job; try again.")
            if isinstance(error, AppError) and error.status_code == 409:
                # The queue refused it: another job occupies the session.
                raise
            raise AppError(
                "Could not queue this session's job; try again.", status_code=503, retryable=True,
            ) from error

        public_job = self.jobs.public_job(job)

        def attach(current: dict[str, Any]) -> Any:
            current["job"] = public_job
            return None

        session = await self.sessions.update(session_id, attach)
        logger.info(
            "%s queued for session %s (job %s).",
            task_type,
            session_id,
            job.get("id"),
            extra=log_context(session_id, stage, job_id=str(job.get("id")), task_type=task_type),
        )
        return {"session": self.sessions.public_session(session), "job": public_job}

    async def _release_admission(self, session_id: str, message: str) -> None:
        """Undo a won admission that will get no job: flip ``queued`` to
        ``failed`` so the card offers Re-run instead of reading as in flight.

        Guarded on the session still being ``queued`` — the state this call's
        own admission put it in — so a concurrent legitimate writer that has
        since moved it on is never overwritten. Best-effort itself: if this
        write fails too, ``JobQueueService.reconcile_orphans`` still fails a
        queued session with no job, and the caller's own error is the one
        worth surfacing.
        """

        def fail_if_still_queued(current: dict[str, Any]) -> Any:
            if current.get("status") != SessionStatus.QUEUED:
                return False
            current["status"] = SessionStatus.FAILED
            current["error"] = message
            return None

        try:
            await self.sessions.update(session_id, fail_if_still_queued)
        except Exception:
            logger.error(
                "Could not release the admission of session %s; the orphan sweep will fail it.",
                session_id,
                exc_info=True,
                extra=log_context(session_id, "session_admission"),
            )

    async def _queue_job(
        self,
        session: dict[str, Any],
        task_type: str,
        payload: dict[str, Any],
        *,
        stage: str,
    ) -> dict[str, Any]:
        """Admit the session (queued, atomically) and enqueue ``task_type`` for
        it. Used by :meth:`start_processing` / :meth:`start_auto_crop`, which
        have no reset to fold into the admission and no destructive cleanup to
        run in between — see :meth:`rerun_session` for the case that does.
        """
        await self._admit(session)
        return await self._enqueue_and_attach(str(session["id"]), task_type, payload, stage=stage)

    async def rerun_session(self, session_id: str) -> dict[str, Any]:
        """Re-run a session's own run in place under the SAME id.

        *Its own* run: what a re-run means depends on the session. A standard
        session (and a clip child, whose video is one clip) resets its
        outputs/pipeline, drops the old assessment rows and score artifacts and
        re-queues ``process_session``. A long recording re-queues ``auto_crop``
        — segmentation is its run — keeping its exported MP4s and the child
        sessions cut from them, which stay valid assessments of clips taken
        from the same source video.

        Admission happens before any of the destructive cleanup below: this
        used to delete artifacts and assessment rows first and only then try
        to admit, so a rerun that lost the 409 race could destroy a
        concurrently-running attempt's fresh outputs on its way to being
        refused (test_a_refused_rerun_never_deletes_the_running_sessions_artifacts).
        Admitting first means the cheap ``_ready_to_start`` check plus
        ``_admit``'s own race handling both run — and can both refuse — before
        a single file or row this call does not own is touched.
        """
        return await self._rerun(session_id)

    async def redetect_session(self, session_id: str, detection: dict[str, Any]) -> dict[str, Any]:
        """Re-run a long recording's segmentation under new detection settings.

        Exactly :meth:`rerun_session` for a long recording (exported clips and
        their child sessions stay; the new split replaces the clip list when
        the job succeeds), with ``detection`` — the session fields
        ``DetectionSettingsFields.session_fields`` resolves — written in the
        same admission write, so the settings and the run they belong to are
        claimed together and a refused request changes nothing.
        """
        return await self._rerun(session_id, detection=detection)

    async def _rerun(self, session_id: str, *, detection: dict[str, Any] | None = None) -> dict[str, Any]:
        """The body :meth:`rerun_session` and :meth:`redetect_session` share;
        ``detection`` is the extra reset only a re-detect has."""
        session = await self._ready_to_start(session_id)
        task_type = self._task_type_for(session)
        # A clip child is marked against its recording's case study and rubric
        # choice as they are now, whichever door re-ran it.
        recording = await self._recording_of(session)
        if detection is not None and task_type != TaskType.AUTO_CROP:  # a clip child is never AUTO_CROP
            raise AppError("Only a recording split into clips can be re-detected.", status_code=409)

        reset_pipeline = {
            "startedAt": None,
            "endedAt": None,
            "runtimeSeconds": None,
            "mode": self.settings.whisperx_device,
        }

        def reset(current: dict[str, Any]) -> None:
            if task_type == TaskType.AUTO_CROP:
                # Segmentation re-run. Clear only what was just deleted or
                # superseded: the standard-pipeline outputs whose files
                # ``_delete_artifacts`` unlinks below (leftovers from a run
                # that should never have happened), and the export record for
                # a plan this run is about to replace. The clip list stays —
                # ``ClipService.auto_crop_session_by_id`` replaces it wholesale
                # when it succeeds, so clearing it here would only cost the
                # user the timeline they adjusted if this run fails too.
                outputs = current.get("outputs")
                if isinstance(outputs, dict):
                    for key in _OUTPUT_ARTIFACT_KEYS:
                        outputs.pop(key, None)
                current["clipExport"] = None
            else:
                current["outputs"] = {}
            current["pipeline"] = dict(reset_pipeline)
            if detection is not None:
                current.update(detection)
            _inherit_marking_inputs(current, recording, case_study=True, rubric=True)
            # status/error are set by ``_admit`` itself in the same write.

        await self._admit(session, reset=reset)

        # From here on this call has won the run: nothing else can be scoring
        # this session while it holds no job (``_admit`` is what makes a job
        # possible), so the destructive cleanup below is safe unconditionally.
        #
        # Remove stale score artifacts so a failed re-run never leaves last
        # run's scores behind masquerading as current. That includes
        # ``scores/panel/<id>/``: a re-run means "mark this again", and a
        # panel used to adopt the marker sheets written against the previous
        # transcript because nothing in the session's lifecycle owned that dir.
        self._delete_artifacts(session, keep_clips=True, keep_owned_video=True)
        # Wipe the whole WhisperX artifact dir too: its cache lookup has a
        # latest-file fallback, so any unrecorded leftover JSON from an old
        # attempt would silently skip re-transcription on this re-run.
        self._rmtree(self.settings.paths.output_whisperx_dir / session_id)
        # Required, not best-effort: a rerun whose assessment-row delete fails
        # must not proceed to re-queue a run that would leave the old rows
        # stale — and duplicated, once the fresh run finishes and writes its
        # own. Unlike the artifact cleanup above (files, safe to retry), a
        # left-behind assessment row is a second source of truth the next
        # successful run would silently coexist with.
        try:
            await self._required(
                "delete assessments", session_id, self.assessments.delete_session_results(session_id),
                failure_message="Re-run could not clear this session's previous results; try again.",
                stage="session_rerun",
            )
        except AppError as error:
            # Admission already flipped the session to queued; with no job
            # coming, leaving it there would strand it exactly as a failed
            # enqueue would.
            await self._release_admission(session_id, error.message)
            raise

        if task_type == TaskType.AUTO_CROP:
            payload: dict[str, Any] = {
                "workflow": session.get("workflow"),
                "segmentation": (detection or session).get("segmentation"),
                "rerun": True,
            }
        elif task_type == TaskType.STITCH_RECORDING:
            # A re-run is a request to run the session, so the join hands it on
            # to the workflow whatever the upload once asked.
            payload = {
                "uploadId": (session.get("upload") or {}).get("id"),
                "workflow": session.get("workflow"),
                "autoProcess": True,
                "rerun": True,
            }
        else:
            payload = {
                "parentSessionId": session.get("parentSessionId"),
                "clipId": (session.get("clipSource") or {}).get("clipId"),
                "rerun": True,
            }
        return await self._enqueue_and_attach(session_id, task_type, payload, stage="session_rerun")

    async def _recording_of(self, session: dict[str, Any]) -> dict[str, Any] | None:
        """The recording a clip child was cut from; None for any other session,
        or when the recording is gone."""
        parent_id = session.get("parentSessionId")
        if not parent_id:
            return None
        try:
            return await self.sessions.read(str(parent_id))
        except FileNotFoundError:
            return None

    async def rubric_choice_for_rescore(
        self, branches: frozenset[ScoringBranch], version_id: str | None,
    ) -> dict[str, Any] | None:
        """The communication rubric record a re-score re-pins its session(s)
        to, or None to leave the pin alone (a clip child then takes its
        recording's). 422 when a version is named but communication is not
        being redone (the pin is what the communication sheet was marked
        against); 404 for an unknown version."""
        if not version_id:
            return None
        if ScoringBranch.COMMUNICATION not in branches:
            raise AppError(
                "A communication rubric version only applies when the communication marks are redone.",
                status_code=422,
                retryable=False,
            )
        if self.rubrics is None:
            raise RuntimeError("Communication rubric versions are not configured; a re-score cannot re-pin one.")
        try:
            choice = await self.rubrics.version_choice(version_id)
        except RubricVersionNotFound as error:
            raise AppError(str(error), status_code=404, retryable=False) from error
        return {**choice, "changedAt": utc_now_iso()}

    async def rescore_session(
        self,
        session_id: str,
        branches: frozenset[ScoringBranch],
        *,
        communication_rubric_version_id: str | None = None,
        rubric_choice: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Redo the chosen scoring branches of a session in place, keeping its
        transcript.

        A re-run (:meth:`rerun_session`) throws everything away and
        re-transcribes — tens of minutes of GPU — which is far more than an
        examiner needs after editing the communication rubric or switching the
        scoring model: those only change what the *scorers* say about a
        transcript that is still good. This removes just the selected branches'
        outputs and re-queues ``process_session``; the pipeline's cached-
        transcript path then reuses the transcript, the audio and the audio-
        professionalism sheet (see :class:`ScoringBranch`) and any branch not
        selected, and regenerates only the missing outputs.

        Refusals, all before anything is written or deleted: 422 for no branch;
        409 for a session already in flight, a long recording (it is not scored
        itself — re-score its clips), or one with no transcript on disk (use
        Re-run). A purged source video is fine: the transcript is what counts.

        Same discipline as a re-run: admit first (the reset rides in the same
        write as the ``queued`` flip, and re-checks eligibility on the freshly
        read row, so of two racing requests exactly one is admitted), then the
        destructive cleanup, then enqueue. The assessment rows are dropped
        *before* any file is deleted, unlike ``rerun_session`` which deletes
        files first: the persistence step re-records every result from the
        outputs, so a surviving row would be a stale second source of truth.
        What each failure leaves — always a ``failed`` session that Re-score or
        Re-run can pick up, never a job:

        * row delete fails: rows and every sheet still on disk (only the
          session's references to the chosen outputs are gone);
        * a sheet survives deletion (verified, not assumed): rows gone, the
          sheets that could be removed are gone; the 500 says to try again.

        What the redone branches are marked against is refreshed in the same
        admission write. A clip child takes its recording's current case study
        (content) and communication rubric choice (communication), as a
        re-assessment of the clip would. ``communication_rubric_version_id``
        (only with the communication branch) re-pins the session to that
        version instead — the one way to re-mark a session that is already
        marked against an edited rubric, since the pin cannot otherwise change
        once communication marks exist; without it a standalone session keeps
        its pin. ``rubric_choice`` is that version already resolved, for a
        batch that resolves it once.
        """
        if not branches:
            raise AppError("Choose at least one part of the marking to redo.", status_code=422, retryable=False)
        if rubric_choice is None:
            rubric_choice = await self.rubric_choice_for_rescore(branches, communication_rubric_version_id)
        selected = sorted(branches)
        recorded_paths: dict[str, Any] = {}

        def reset(current: dict[str, Any]) -> None:
            self._require_rescorable(current)
            outputs = current.get("outputs")
            pipeline = current.setdefault("pipeline", {})
            steps = pipeline.get("steps")
            stale_steps = [PipelineStep.ASSESSMENT_PERSISTENCE]
            recorded_paths.clear()
            for branch in selected:
                key = _BRANCH_OUTPUT_KEYS[branch]
                output = outputs.pop(key, None)
                recorded_paths[key] = output.get("absolutePath") if isinstance(output, dict) else None
                stale_steps.append(OUTPUT_SPECS[key].step)
            if isinstance(steps, dict):
                for step in stale_steps:
                    steps.pop(step, None)
            pipeline["startedAt"] = None
            pipeline["endedAt"] = None
            pipeline["runtimeSeconds"] = None
            sync_current_step(pipeline)
            redo_communication = ScoringBranch.COMMUNICATION in branches
            # Whatever this run marks: the selected branches (popped above) and
            # any branch with no sheet to keep, which the pipeline fills in too.
            _inherit_marking_inputs(
                current,
                recording,
                case_study=not outputs.get(OutputKey.SCORES),
                rubric=rubric_choice is None and not outputs.get(OutputKey.COMMUNICATION_SCORES),
            )
            if redo_communication and rubric_choice is not None:
                current[COMMUNICATION_RUBRIC_KEY] = dict(rubric_choice)

        judged = await self._ready_to_start(session_id, needs_video=False)
        recording = await self._recording_of(judged)
        session = await self._admit(judged, reset=reset, needs_video=False)
        try:
            await self._required(
                "delete assessments", session_id, self.assessments.delete_session_results(session_id),
                failure_message="Re-score could not clear this session's previous results; try again.",
                stage="session_rescore",
            )
        except AppError as error:
            await self._release_admission(session_id, error.message)
            raise
        survivors = self._delete_branch_artifacts(session_id, selected, recorded_paths)
        if survivors:
            # A sheet that outlives its deletion (a locked file, a permission)
            # would be adopted by the pipeline's output discovery and the
            # "re-score" would quietly re-record the old marks. Never queue it.
            logger.error(
                "Re-score of session %s could not remove: %s",
                session_id,
                ", ".join(str(path) for path in survivors),
                extra=log_context(session_id, "session_rescore"),
            )
            message = "Could not clear this session's previous marks; try again."
            await self._release_admission(session_id, message)
            raise AppError(message, status_code=500, retryable=True)
        return await self._enqueue_and_attach(
            session_id,
            TaskType.PROCESS_SESSION,
            {
                "parentSessionId": session.get("parentSessionId"),
                "clipId": (session.get("clipSource") or {}).get("clipId"),
                "rescore": True,
                "branches": [str(branch) for branch in selected],
            },
            stage="session_rescore",
        )

    async def rescore_clips(
        self,
        parent_id: str,
        branches: frozenset[ScoringBranch],
        clip_ids: list[str] | None = None,
        *,
        communication_rubric_version_id: str | None = None,
    ) -> dict[str, Any]:
        """Re-score the clip assessments of a long recording, answering each clip
        separately (``results[]``, in clip order, like ``ClipService.assess_clips``).

        Each clip's child session goes through :meth:`rescore_session`, so every
        refusal — in flight, no transcript yet — is that child's own result
        rather than a failure of the batch; only a missing or non-long parent
        fails the request. ``clip_ids`` limits the batch (an unknown id is
        reported, not ignored); without it every clip that can be assessed is
        considered, a clip nobody has assessed yet being reported as skipped.
        """
        if not branches:
            raise AppError("Choose at least one part of the marking to redo.", status_code=422, retryable=False)
        parent = await self.sessions.read(parent_id)
        if self._task_type_for(parent) != TaskType.AUTO_CROP:
            raise AppError("Only a long recording has clip assessments to re-score.", status_code=409, retryable=False)
        # Resolved once: an unknown version fails the request, not every clip.
        rubric_choice = await self.rubric_choice_for_rescore(branches, communication_rubric_version_id)
        by_id = {str(clip.get("id")): clip for clip in session_clips(parent) if isinstance(clip, dict)}
        targets = (
            list(clip_ids)
            if clip_ids is not None
            else [clip_id for clip_id, clip in by_id.items() if str(clip.get("kind") or "").lower() != ClipKind.INTERMISSION]
        )
        results: list[dict[str, Any]] = []

        def skipped(clip_id: str, code: RescoreCode, message: str, status_code: int, child_id: str | None = None):
            entry = {"clipId": clip_id, "ok": False, "code": code, "error": message, "statusCode": status_code}
            if child_id is not None:
                entry["sessionId"] = child_id
            results.append(entry)

        for clip_id in targets:
            if clip_id not in by_id:
                skipped(clip_id, RescoreCode.NOT_FOUND, "Clip not found for this session.", 404)
                continue
            children = await self.sessions.repository.find_clip_children(parent_id, clip_id)
            if not children:
                skipped(clip_id, RescoreCode.NOT_ASSESSED, "This clip has not been assessed yet.", 409)
                continue
            child_id = str(children[0]["id"])
            try:
                outcome = await self.rescore_session(child_id, branches, rubric_choice=rubric_choice)
            except RescoreRefused as error:
                skipped(clip_id, error.code, error.message, error.status_code, child_id)
                continue
            except SessionInFlightError as error:
                skipped(clip_id, RescoreCode.IN_FLIGHT, error.message, error.status_code, child_id)
                continue
            except AppError as error:
                skipped(clip_id, RescoreCode.FAILED, error.message, error.status_code, child_id)
                continue
            except FileNotFoundError:
                skipped(clip_id, RescoreCode.NOT_FOUND, "Session not found.", 404, child_id)
                continue
            results.append(
                {"clipId": clip_id, "sessionId": child_id, "ok": True, "code": RescoreCode.OK, "job": outcome["job"]},
            )
        return {"results": results}

    def _require_rescorable(self, session: dict[str, Any]) -> None:
        """Refuse (409) a session a re-score cannot work on. Runs inside the
        admission mutator, on the freshly read row."""
        if self._task_type_for(session) == TaskType.AUTO_CROP:
            raise RescoreRefused(
                "A long recording is not scored itself. Re-score its clips from the Clip Assessments card instead.",
                RescoreCode.NOT_RESCORABLE,
            )
        outputs = session.get("outputs")
        if existing_file(outputs.get(OutputKey.TRANSCRIPT) if isinstance(outputs, dict) else None) is None:
            raise RescoreRefused(
                "This session has no transcript to re-score from. Use Re-run to transcribe and mark it again.",
                RescoreCode.NO_TRANSCRIPT,
            )

    def _delete_branch_artifacts(
        self, session_id: str, branches: list[ScoringBranch], recorded_paths: dict[str, Any],
    ) -> list[Path]:
        """Remove the chosen branches' sheets and nothing else: never the
        transcript, WhisperX directory, audio or the other branch.

        Both the recorded path and the conventional one go, with the scorer's
        crash-checkpoint sidecar beside each: a sheet on disk but unrecorded is
        adopted by the pipeline's output discovery, which would defeat the
        re-score. Content also owns ``scores/panel/<id>/``. Best-effort like
        every file removal here, but the caller is told what survived: a sheet
        left behind must stop the re-score, so the return value is the paths
        still present afterwards.
        """
        if not SessionArtifacts.valid_id(session_id):
            return []
        doomed: list[Path] = []
        paths = self.settings.paths
        conventional = {
            OutputKey.SCORES: paths.output_scores_dir / f"{session_id}.json",
            OutputKey.COMMUNICATION_SCORES: paths.output_communication_scores_dir / f"{session_id}.json",
        }
        for branch in branches:
            key = _BRANCH_OUTPUT_KEYS[branch]
            for path_value in {recorded_paths.get(key), str(conventional[key])}:
                for target in (path_value, self._checkpoint_sidecar(path_value)):
                    self._unlink(target)
                    if target:
                        doomed.append(Path(str(target)))
        if ScoringBranch.CONTENT in branches:
            panel_dir = paths.output_scores_panel_dir / session_id
            self._rmtree(panel_dir)
            doomed.append(panel_dir)
        return [path for path in doomed if path.exists() or path.is_symlink()]

    def _delete_artifacts(
        self,
        session: dict[str, Any],
        *,
        keep_clips: bool = False,
        keep_owned_video: bool = False,
    ) -> None:
        """Remove on-disk artifacts recorded on the session. Best-effort: a
        missing or locked file must never fail the operation.

        Never touches the case study PDF (shared, ref-counted rubric asset)."""
        outputs = session.get("outputs") if isinstance(session.get("outputs"), dict) else {}
        session_id = str(session.get("id") or "")
        if not SessionArtifacts.valid_id(session_id):
            return
        for path in SessionArtifacts(self.settings).owned_paths(
            session, keep_clips=keep_clips, keep_upload=keep_owned_video,
        ):
            if path.is_symlink() or not path.is_dir():
                self._unlink(path)
            else:
                self._rmtree(path)
        for key in _OUTPUT_ARTIFACT_KEYS:
            item = outputs.get(key)
            if isinstance(item, dict):
                self._unlink(item.get("absolutePath"))
                # ...and the scorer's crash-checkpoint sidecar beside it. The
                # assessor (single mode) and the adjudicator (panel) both write
                # one next to scores/<id>.json under a dotted name the session
                # row never records, so nothing else would ever remove it.
                self._unlink(self._checkpoint_sidecar(item.get("absolutePath")))

        if not keep_clips:
            clips = outputs.get("videoClips")
            if isinstance(clips, list):
                for clip in clips:
                    if isinstance(clip, dict):
                        self._unlink(clip.get("absolutePath"))
            # The whole per-session clip directory (parent owns its clips).
            # Guarded on the id: an empty one resolves to the clips *root*.
            if session_id:
                self._rmtree(self.settings.paths.output_clips_dir / session_id)

        # A clip child's video IS the parent's exported clip — deleting it would
        # corrupt the parent. Only a top-level session owns its uploaded video.
        if not keep_owned_video and not session.get("parentSessionId"):
            video = (session.get("files") or {}).get("video") or {}
            self._unlink(video.get("absolutePath"))

        # The panel marking directory — every marker's sheet, adjudication.json
        # and their own checkpoints — is the session's own artefact, with no
        # ``keep_`` case: unlike clips (a child may hold one) or the video (a
        # child's is the parent's), nobody else can be pointing at it. Removing
        # it here gives delete *and* re-run the right behaviour at once.
        if session_id:
            self._rmtree(self.settings.paths.output_scores_panel_dir / session_id)

    @staticmethod
    async def _required(
        action: str, session_id: str, coro: Any, *, failure_message: str, stage: str,
    ) -> None:
        """Run one DB step that the caller's operation cannot proceed without;
        a failure stops that operation rather than being swallowed. Shared by
        ``_delete_one`` (a delete) and ``rerun_session`` (dropping the old
        assessment rows before re-queuing) — each names its own
        ``failure_message`` because "did not complete" means something
        different in each caller's context, and its own ``stage`` for the log.
        """
        try:
            await coro
        except Exception as error:
            logger.error(
                "Required step failed (%s) for session %s.",
                action,
                session_id,
                exc_info=True,
                extra=log_context(session_id, stage),
            )
            raise AppError(failure_message, status_code=500, retryable=True) from error

    async def _best_effort_delete_committed_video(self, session: dict[str, Any]) -> None:
        """Remove a top-level session's committed video object from object
        storage, after every DB step for it has already succeeded.

        Best-effort and logged, not required: the session row is already
        gone by this point, so there is nothing left to mark on a failure —
        the object would simply be retried by a human operator or a future
        sweep, not by this call. (A durable retry queue for orphaned objects
        is out of scope here.) A clip child's video is its parent's exported
        clip, never its own to delete, so this only ever runs for a
        parent-less session. The case study PDF is a shared, ref-counted
        rubric asset and is never touched by any deletion path.
        """
        if self.storage is None or session.get("parentSessionId"):
            return
        files = session.get("files") or {}
        # The joined video, and the parts it was joined from while a join has
        # not finished (or its clean-up did not).
        sources = [files.get("video"), *(files.get("videoParts") or [])]
        session_id = str(session.get("id") or "")
        for source in sources:
            storage_ref = source.get("storageRef") if isinstance(source, dict) else None
            if not isinstance(storage_ref, dict):
                continue
            try:
                await self.storage.delete_committed_object(storage_ref)
            except Exception:
                logger.warning(
                    "Could not delete committed video object for session %s; the session row is "
                    "already gone, so this is left for an operator to clean up by hand.",
                    session_id,
                    exc_info=True,
                    extra=log_context(session_id, "session_delete"),
                )

    @staticmethod
    def _unlink(path_value: Any) -> None:
        if not path_value:
            return
        try:
            Path(str(path_value)).unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not delete artifact file %s.", path_value, exc_info=True)

    @staticmethod
    def _checkpoint_sidecar(path_value: Any) -> str | None:
        """The crash-checkpoint file a scorer writes beside its output.

        Mirrors ``scripts/scorer_checkpoint.checkpoint_path_for_output``. The
        API cannot import ``scripts/`` — the dependency runs the other way,
        through ``llm_bootstrap`` — so the two spellings are pinned against
        each other by ``tests/test_session_maintenance.py`` instead.
        """
        if not path_value:
            return None
        path = Path(str(path_value))
        return str(path.with_name(f".{path.name}.checkpoint.json"))

    @staticmethod
    def _rmtree(path: Path) -> None:
        try:
            if any(parent.is_symlink() for parent in path.parents):
                return
            if path.is_symlink():
                path.unlink(missing_ok=True)
            elif path.exists():
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            logger.debug("Could not delete artifact directory %s.", path, exc_info=True)
