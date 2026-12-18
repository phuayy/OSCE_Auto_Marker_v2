"""The jobs that follow a session's video becoming durable.

Two places make a session's source video durable and then hand it on: the
upload's assembly (one recording) and the ``stitch_recording`` job (several,
joined into one). Both queue exactly the same successors, so the rule lives
here once: ``prepare_media`` always (what the player needs, whatever the camera
wrote, even for an upload that waits to be started), plus the workflow's job —
``process_session`` or ``auto_crop`` — when the session is to be processed.

The jobs are queued unstarted. The caller writes the session first, from
:meth:`FollowOnJobs.apply`, and starts them afterwards, so a job never runs
against a document that does not yet say it exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.domain.enums import MediaPreparationStatus, TaskType
from app.domain.sessions import SessionStatus, task_type_for_workflow
from app.services.job_queue_service import JobQueueService


@dataclass(frozen=True)
class FollowOnJobs:
    """The queued, not yet started, successors of a committed video."""

    main: dict[str, Any] | None
    media: dict[str, Any]
    public_main: dict[str, Any] | None

    @property
    def to_start(self) -> list[dict[str, Any]]:
        return [job for job in (self.main, self.media) if job]

    @property
    def status(self) -> SessionStatus:
        return SessionStatus.QUEUED if self.main else SessionStatus.UPLOADED

    def apply(self, session: dict[str, Any], video: dict[str, Any]) -> None:
        """Write the successors onto a session document: the video's ``media``
        record (so the workspace can say a copy is on its way), the status, and
        ``job`` when a processing job follows."""
        video["media"] = {"status": MediaPreparationStatus.QUEUED, "error": None}
        session["status"] = self.status
        session["error"] = None
        if self.public_main is not None:
            session["job"] = self.public_main


async def queue_follow_on_jobs(
    jobs: JobQueueService,
    session_id: str,
    *,
    upload_id: str,
    workflow: Any,
    should_process: bool,
    handoff_from: TaskType | None = None,
) -> FollowOnJobs:
    """Queue ``prepare_media`` and, when ``should_process``, the workflow's job.

    ``handoff_from`` names the job doing the handing on (see
    ``JobQueueService.enqueue``), which is how ``stitch_recording`` queues them
    while it still occupies its session.
    """
    main = None
    if should_process:
        main = await jobs.enqueue(
            session_id,
            task_type_for_workflow(workflow),
            {"uploadId": upload_id, "workflow": workflow},
            auto_start=False,
            handoff_from=handoff_from,
        )
    # Runs beside the processing job, never instead of it, and is queued even
    # for an upload that waits to be started: the player needs it as soon as
    # anyone opens the session.
    media = await jobs.enqueue(
        session_id, TaskType.PREPARE_MEDIA, {"uploadId": upload_id}, auto_start=False, handoff_from=handoff_from,
    )
    return FollowOnJobs(main=main, media=media, public_main=jobs.public_job(main))
