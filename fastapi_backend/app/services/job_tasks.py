"""The job task-type registry.

Every durable background task is declared here once, with the handler that runs
it and the one policy question the queue has to answer about it: does the queue
drive the session's status, or does the handler?

That flag exists because the tasks are not alike. ``process_session`` and
``auto_crop`` own the session outright — while they run the session is
``processing``, the frontend refuses to open it, and a failure makes the session
terminal. ``export_clips`` is the opposite: the user is sitting in that session's
timeline editor watching clips appear, so flipping the session to ``processing``
would eject them, and a failed export must not bury a session whose clip list is
still perfectly good. Those tasks report progress on their own record instead.
The same answer decides what keeps a session in flight: only a
job of a status-owning type can ever move a session out of ``queued`` or
``processing``, so ``JobQueueService.reconcile_orphaned_sessions`` counts those
and nothing else.

``prepare_media`` goes one step further: it runs *beside* the session's main
job (``auto_crop`` or ``process_session``), so it does not even take over
``session.job`` — the card's gauge and the Re-run button read that record, and
a side task finishing first must not replace the job they describe.

A third question decides admission: does the task *occupy* the session?
``process_session``, ``auto_crop`` and ``export_clips`` each rewrite what the
session is — its outputs, its clip list, its ``clipExport`` record — so at most
one of them may be queued or running per session, whatever ``session.status``
says (an export never moves it). ``prepare_media`` only adds the player's
derivatives beside whatever runs, so it occupies nothing. The job rows are the
authority on this: ``JobQueueService.ensure_session_unoccupied`` reads them.

``stitch_recording`` is the one task that hands its session on: it joins an
upload's recordings and then queues the successors itself (see
``app.services.recording_stitching``), which is why ``JobQueueService.enqueue``
can excuse it from the occupancy it still holds while it does, and why the
queue stops speaking for it once it has (``JobTaskSpec.handed_on``): a retry,
or a manual rerun, of a join that is already the session's video must not pull
the session back from the jobs it was handed to.

Each task also belongs to a **lane** (``JobLane``): the pool of local worker
slots it runs in. ``prepare_media`` has its own, so a transcode starts at once
instead of queueing behind the scoring runs that hold every main slot, and never
takes a main slot from them. Lanes are a local-backend concept — under Hatchet
the worker's own slots bound the machine, and nothing here is consulted.

Adding a task type means adding one entry here — the executor has no per-type
branches left to edit.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from app.core.exceptions import AppError
from app.domain.enums import JobLane, TaskType
from app.domain.session_lifecycle import fail_clip_export
from app.domain.sessions import join_recorded
from app.services.media_preparation import CANCELLED_MESSAGE as MEDIA_CANCELLED_MESSAGE, abandon_media
from app.services.session_service import SessionMutator, SessionPredicate

# (pipeline, clips, session_id, job_payload) -> None
JobHandler = Callable[[Any, Any, str, dict[str, Any]], Awaitable[None]]
# (pipeline, clips, session_id, message, job_id, *, only_if=None) -> None
FinalFailureHandler = Callable[..., Awaitable[None]]

EXPORT_CANCELLED_MESSAGE = "Export was cancelled."


@dataclass(frozen=True)
class JobTaskSpec:
    name: TaskType
    run: JobHandler
    # True when the queue mirrors job state onto session.status (queued ->
    # "queued", running -> "processing") and marks the session failed when the
    # job's retries are exhausted. False when the handler owns that itself.
    owns_session_status: bool = True
    # True when the queue mirrors the job record onto ``session.job``. False
    # for a side task that runs alongside the session's main job.
    mirrors_session_job: bool = True
    # True when the task rewrites the session (outputs, clip list,
    # clipExport): no other occupying task may start while one is queued or
    # running. False for a side task that only adds beside whatever runs.
    occupies_session: bool = True
    # What the user is told when this task is why a request was refused.
    activity: str = "Another job"
    # The pool of local worker slots the task runs in.
    lane: JobLane = JobLane.MAIN
    # For a task that reports on its own record: the mutator that ends that
    # record as failed (given the reason) when its job can never run again
    # (cancelled, failed for good without ``on_final_failure``, or no job row
    # left).
    # Called as ``abandon(message, job_id=...)``; ``job_id`` is the job being
    # ended, or None when no job row is left (``reconcile_orphans``).
    abandon: Callable[..., SessionMutator] | None = None
    # The reason ``abandon`` records when the job is cancelled. A cancel is
    # not a failure: nothing is announced for it.
    cancelled_message: str = "Cancelled."
    # For a task that reports on its own record: what runs once its job has
    # failed for good (a non-retryable error, the last attempt, or attempts
    # exhausted at claim) — end the record and announce the failure, once.
    # The handler itself never writes ``failed`` or notifies, because only the
    # queue knows whether a retry follows. Unset, ``abandon`` ends the record
    # and nothing is announced.
    on_final_failure: FinalFailureHandler | None = None
    # For a task that hands its session on to other jobs: whether, judged on
    # the session document, it already has. From then on the queue mirrors
    # nothing of this job onto the session's status, and never fails the
    # session for it — the successors own the session now.
    handed_on: Callable[[dict[str, Any]], bool] | None = None


async def _run_process_session(pipeline: Any, _clips: Any, session_id: str, _payload: dict[str, Any]) -> None:
    await pipeline.process_session_by_id(session_id, allow_processing=True)


async def _run_auto_crop(_pipeline: Any, clips: Any, session_id: str, _payload: dict[str, Any]) -> None:
    await clips.auto_crop_session_by_id(session_id, allow_processing=True)


async def _run_prepare_media(pipeline: Any, _clips: Any, session_id: str, _payload: dict[str, Any]) -> None:
    await pipeline.prepare_media_by_id(session_id)


async def _run_stitch_recording(pipeline: Any, _clips: Any, session_id: str, payload: dict[str, Any]) -> None:
    await pipeline.stitch_recording_by_id(session_id, payload)


async def _run_export_clips(_pipeline: Any, clips: Any, session_id: str, payload: dict[str, Any]) -> None:
    await clips.export_clips_by_id(session_id, payload)


async def _fail_export_clips(
    _pipeline: Any,
    clips: Any,
    session_id: str,
    message: str,
    job_id: str | None,
    *,
    only_if: SessionPredicate | None = None,
) -> None:
    await clips.fail_export(session_id, message, job_id=job_id, only_if=only_if)


def abandon_clip_export(message: str, *, job_id: str | None = None) -> SessionMutator:
    return lambda session: fail_clip_export(session, message, job_id=job_id)


JOB_TASK_TYPES: dict[str, JobTaskSpec] = {
    spec.name: spec
    for spec in (
        JobTaskSpec(name=TaskType.PROCESS_SESSION, run=_run_process_session, activity="Processing"),
        JobTaskSpec(
            name=TaskType.STITCH_RECORDING,
            run=_run_stitch_recording,
            activity="Joining recordings",
            handed_on=join_recorded,
        ),
        JobTaskSpec(name=TaskType.AUTO_CROP, run=_run_auto_crop, activity="Splitting into clips"),
        JobTaskSpec(
            name=TaskType.EXPORT_CLIPS,
            run=_run_export_clips,
            owns_session_status=False,
            activity="A clip export",
            abandon=abandon_clip_export,
            cancelled_message=EXPORT_CANCELLED_MESSAGE,
            on_final_failure=_fail_export_clips,
        ),
        JobTaskSpec(
            name=TaskType.PREPARE_MEDIA,
            run=_run_prepare_media,
            owns_session_status=False,
            mirrors_session_job=False,
            occupies_session=False,
            activity="Preparing the video",
            lane=JobLane.MEDIA,
            abandon=abandon_media,
            cancelled_message=MEDIA_CANCELLED_MESSAGE,
        ),
    )
}


# Every task type that occupies its session (see the module docstring).
OCCUPYING_TASK_TYPES: frozenset[str] = frozenset(
    name for name, spec in JOB_TASK_TYPES.items() if spec.occupies_session
)


# Every task type whose jobs drive ``session.status`` (see the module docstring).
STATUS_OWNING_TASK_TYPES: frozenset[str] = frozenset(
    name for name, spec in JOB_TASK_TYPES.items() if spec.owns_session_status
)


def get_task_spec(task_type: str) -> JobTaskSpec:
    spec = JOB_TASK_TYPES.get(str(task_type))
    if spec is None:
        raise AppError(f"Unsupported job task type: {task_type}", status_code=500)
    return spec


def queue_owns_session_status(task_type: str) -> bool:
    """Whether the queue may write session.status for this task type.

    Looked up leniently: an unknown type reaching the status-sync path (a job row
    written by an older build, say) keeps the historical behaviour rather than
    silently going unreported.
    """
    spec = JOB_TASK_TYPES.get(str(task_type))
    return True if spec is None else spec.owns_session_status


__all__ = [
    "JOB_TASK_TYPES",
    "OCCUPYING_TASK_TYPES",
    "STATUS_OWNING_TASK_TYPES",
    "JobTaskSpec",
    "get_task_spec",
    "occupies_session",
    "queue_owns_session_status",
    "session_busy_message",
    "task_abandon",
    "task_cancelled_message",
    "task_final_failure",
    "task_lane",
]


def queue_mirrors_session_job(task_type: str) -> bool:
    """Whether the queue may write ``session.job`` for this task type. Lenient
    for an unknown type, like ``queue_owns_session_status``."""
    spec = JOB_TASK_TYPES.get(str(task_type))
    return True if spec is None else spec.mirrors_session_job


def occupies_session(task_type: str) -> bool:
    """Whether a job of this type occupies its session. Lenient for an unknown
    type the other way round from a side task: it occupies, so a row written by
    an older build is never run beside something it could overwrite."""
    spec = JOB_TASK_TYPES.get(str(task_type))
    return True if spec is None else spec.occupies_session


def session_busy_message(task_type: str) -> str:
    """The 409 a request gets when a job of ``task_type`` occupies its session."""
    spec = JOB_TASK_TYPES.get(str(task_type))
    activity = spec.activity if spec is not None else "Another job"
    return f"{activity} is still running for this session. Wait for it to finish, then try again."


def task_handed_on(task_type: str, session: dict[str, Any]) -> bool:
    """Whether a job of this type has already handed ``session`` on (see
    ``JobTaskSpec.handed_on``). False for every task that never hands on."""
    spec = JOB_TASK_TYPES.get(str(task_type))
    return spec is not None and spec.handed_on is not None and spec.handed_on(session)


def task_abandon(task_type: str) -> Callable[[str], SessionMutator] | None:
    """How this task type's own record is failed when its job is gone, or None."""
    spec = JOB_TASK_TYPES.get(str(task_type))
    return None if spec is None else spec.abandon


def task_lane(task_type: str) -> JobLane:
    """The worker-slot lane for this task type. Lenient for an unknown type, like
    ``queue_owns_session_status``: it runs in the main lane."""
    spec = JOB_TASK_TYPES.get(str(task_type))
    return JobLane.MAIN if spec is None else spec.lane


def task_cancelled_message(task_type: str) -> str:
    """What a cancelled job of this type records on its own record."""
    spec = JOB_TASK_TYPES.get(str(task_type))
    return "Cancelled." if spec is None else spec.cancelled_message


def task_final_failure(task_type: str) -> FinalFailureHandler | None:
    """How this task type's final failure is recorded and announced, or None."""
    spec = JOB_TASK_TYPES.get(str(task_type))
    return None if spec is None else spec.on_final_failure
