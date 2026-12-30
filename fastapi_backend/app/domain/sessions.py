"""Session vocabulary shared by every service that reads or writes a session.

The status strings are a wire contract with the browser (``src/lib/processingStage.js``
keeps the matching sets), so they are declared once here and imported, never
re-spelled at a call site.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.exceptions import AppError
from app.domain.enums import ClipExportStatus, MediaPreparationStatus, OutputKey, TaskType, Workflow


SESSION_PAYLOAD_SCHEMA_VERSION = 1


class SessionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    schemaVersion: int = Field(
        default=SESSION_PAYLOAD_SCHEMA_VERSION,
        ge=SESSION_PAYLOAD_SCHEMA_VERSION,
        le=SESSION_PAYLOAD_SCHEMA_VERSION,
    )
    id: str
    name: str | None = None
    status: str | None = None
    createdAt: str | None = None
    parentSessionId: str | None = None
    clipSource: dict[str, Any] | None = None
    loaded_version: str | None = Field(default=None, alias="_loadedUpdatedAt")
    createdBy: dict[str, Any] | None = None
    workflow: str | None = None
    error: str | None = None
    segmentation: str | None = None
    segmentationOptions: dict[str, Any] | None = None
    regionFocusOptions: dict[str, Any] | None = None
    corpus: dict[str, Any] | None = None
    upload: dict[str, Any] | None = None
    job: dict[str, Any] | None = None
    pipeline: dict[str, Any] | None = None
    files: dict[str, Any] | None = None
    outputs: dict[str, Any] | None = None
    clipExport: dict[str, Any] | None = None
    transcription: dict[str, Any] | None = None
    communicationRubricAssetId: str | None = None
    communicationRubric: dict[str, Any] | None = None


def validate_session_payload(session: dict[str, Any]) -> None:
    try:
        SessionPayload.model_validate(session)
    except ValidationError as error:
        raise AppError("Invalid session payload.", status_code=500, retryable=False) from error


class SessionStatus(StrEnum):
    WAITING_FOR_UPLOAD = "waiting_for_upload"
    UPLOADING = "uploading"
    ASSEMBLING = "assembling"
    UPLOADED = "uploaded"
    QUEUED = "queued"
    PROCESSING = "processing"
    CROPPED = "cropped"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


# A job (or the upload assembler) is actively writing the session. The frontend
# refuses to open these and shows the stage gauge instead.
IN_FLIGHT_STATUSES: frozenset[str] = frozenset(
    {SessionStatus.ASSEMBLING, SessionStatus.QUEUED, SessionStatus.PROCESSING}
)

# The source video is still arriving: the session has no finished file to
# purge, and the upload that is writing it must not lose it.
UPLOAD_STATUSES: frozenset[str] = frozenset({SessionStatus.WAITING_FOR_UPLOAD, SessionStatus.UPLOADING})

# In-flight statuses that a *job row* is responsible for. ``assembling`` is
# owned by the upload assembler, which has its own startup recovery.
JOB_DRIVEN_STATUSES: frozenset[str] = frozenset({SessionStatus.QUEUED, SessionStatus.PROCESSING})

TERMINAL_STATUSES: frozenset[str] = frozenset(
    {SessionStatus.COMPLETED, SessionStatus.FAILED, SessionStatus.CANCELLED}
)

# Every output slot a session document carries, in the shape a fresh session
# starts with. Kept here (not on a service) because the upload path and the
# clip path both create sessions.
OUTPUT_KEYS: tuple[str, ...] = tuple(OutputKey)


def empty_outputs() -> dict[str, Any]:
    return {key: None for key in OUTPUT_KEYS}


# A clip export / a ``prepare_media`` job that is still expected to read the
# source video (``session.clipExport.status`` / ``files.video.media.status``).
LIVE_CLIP_EXPORT_STATUSES: frozenset[str] = frozenset({ClipExportStatus.QUEUED, ClipExportStatus.RUNNING})
PENDING_MEDIA_STATUSES: frozenset[str] = frozenset(
    {MediaPreparationStatus.QUEUED, MediaPreparationStatus.RUNNING}
)


def _video_record(session: dict[str, Any]) -> dict[str, Any] | None:
    video = (session.get("files") or {}).get("video")
    return video if isinstance(video, dict) else None


def source_video(session: dict[str, Any]) -> dict[str, Any] | None:
    """The session's source-video record while it still has one.

    ``None`` when there is no stored video, and also once the retention sweep
    has claimed it: ``purgedAt`` is written *before* the file is deleted, so a
    record carrying it names a file that is going, whatever its path says.
    """
    video = _video_record(session)
    if video is None or not video.get("absolutePath") or video.get("purgedAt"):
        return None
    return video


def ensure_source_video_kept(session: dict[str, Any]) -> None:
    """409 once the retention sweep has claimed this session's source video.

    Called inside every admission write that queues work reading the source
    (``SessionMaintenanceService._admit``, a clip export's plan, a recrop,
    ``mark_media_queued``), so it is atomic with the sweep's own claim write:
    whichever lands first wins, and the other sees it.
    """
    video = _video_record(session)
    if video is not None and video.get("purgedAt"):
        raise AppError(
            "This session's video was deleted under the video-retention policy.",
            status_code=409,
            retryable=False,
        )


def source_video_in_use(session: dict[str, Any]) -> bool:
    """Whether the session's own record says something may be reading its
    source video: a run in flight, an upload still arriving, a clip export, or
    a playable copy being made.

    The retention sweep claims a video only when this is false, in the same
    write. Each of these states is written before its job is enqueued, so the
    window between "admitted" and "job row exists" is covered here; the job
    rows themselves are checked after the claim (see
    ``SessionMaintenanceService.purge_expired_video``).
    """
    if str(session.get("status") or "").lower() in IN_FLIGHT_STATUSES | UPLOAD_STATUSES:
        return True
    export = session.get("clipExport")
    if isinstance(export, dict) and str(export.get("status")) in LIVE_CLIP_EXPORT_STATUSES:
        return True
    media = (_video_record(session) or {}).get("media")
    return isinstance(media, dict) and str(media.get("status")) in PENDING_MEDIA_STATUSES


def awaiting_join(session: dict[str, Any]) -> bool:
    """Whether the session was uploaded as several recordings that have not
    been joined yet: ``files.videoParts`` and no ``files.video``. Its run is the
    join (``stitch_recording``), and until it succeeds there is no one video for
    anything else to read. Not once the retention sweep has claimed the parts
    (``files.videoPartsPurgedAt``): there is nothing left to join."""
    files = session.get("files")
    if not isinstance(files, dict):
        return False
    return bool(files.get("videoParts")) and not files.get("video") and not files.get("videoPartsPurgedAt")


def join_recorded(session: dict[str, Any]) -> bool:
    """Whether a join's result is the session's video (``files.video.stitch``):
    from then on the ``stitch_recording`` job has handed the session on and
    has no say over it."""
    return bool((_video_record(session) or {}).get("stitch"))


def session_video_path(session: dict[str, Any]) -> Path:
    """The session's source video on local disk, or a 400 when it is not there
    (a 409 once retention has claimed it).

    Every clip operation and the auto-crop job start with this lookup; the
    message names the problem the user can act on (re-upload) rather than the
    ffmpeg error a phantom path would produce later.
    """
    ensure_source_video_kept(session)
    raw = ((session.get("files") or {}).get("video") or {}).get("absolutePath")
    path = Path(str(raw or ""))
    if not raw or not path.exists():
        raise AppError("Video file is missing for this session.", status_code=400, retryable=False)
    return path


def existing_file(meta: dict[str, Any] | None) -> Path | None:
    """The regular file a file-meta dict points at, or ``None`` when it has none.

    A draft clip carries ``absolutePath: None`` (or no key at all), and
    ``Path("")`` is ``Path(".")`` — which exists — so ``Path(str(x or "")).exists()``
    reads "no file" as "the working directory". An ``isDraft`` record is a
    range whose cut has not landed, whatever stale path it may still name.
    """
    if not isinstance(meta, dict) or meta.get("isDraft"):
        return None
    raw = meta.get("absolutePath")
    if not raw:
        return None
    path = Path(str(raw))
    return path if path.is_file() else None


def session_clips(session: dict[str, Any]) -> list[dict[str, Any]]:
    """The clip list, or an empty list when the session has none."""
    outputs = session.get("outputs")
    clips = outputs.get("videoClips") if isinstance(outputs, dict) else None
    return clips if isinstance(clips, list) else []


def is_superseded_clip(child: dict[str, Any], recording: dict[str, Any]) -> bool:
    """Whether ``child`` assessed a clip its recording no longer has.

    Splitting a recording again gives it new clips and keeps the sessions of the
    old ones, so counting both would count a student twice. A child that names
    no clip, and any child of a recording without a clip list, is not
    superseded: no current split has replaced it. A re-cropped clip keeps its
    id. ``AssessmentRepository._is_counted`` is the same rule in SQL.
    """
    clip_source = child.get("clipSource")
    clip_id = clip_source.get("clipId") if isinstance(clip_source, dict) else None
    current = {str(clip["id"]) for clip in session_clips(recording) if isinstance(clip, dict) and clip.get("id")}
    return bool(clip_id and current) and str(clip_id) not in current


def task_type_for_workflow(workflow: Any) -> TaskType:
    """The job that is the run of a session with this ``workflow``: segmentation
    for a long recording, the standard pipeline for everything else. The one
    spelling of the rule, shared by the upload (waiting job, hand-off) and Re-run."""
    return TaskType.AUTO_CROP if str(workflow or "").lower() == Workflow.LONG else TaskType.PROCESS_SESSION


def find_clip(session: dict[str, Any], clip_id: str) -> dict[str, Any]:
    """The clip with ``clip_id`` on this session, or a 404."""
    for clip in session_clips(session):
        if isinstance(clip, dict) and str(clip.get("id")) == str(clip_id):
            return clip
    raise AppError("Clip not found for this session.", status_code=404, retryable=False)


__all__ = [
    "IN_FLIGHT_STATUSES",
    "JOB_DRIVEN_STATUSES",
    "LIVE_CLIP_EXPORT_STATUSES",
    "OUTPUT_KEYS",
    "PENDING_MEDIA_STATUSES",
    "SESSION_PAYLOAD_SCHEMA_VERSION",
    "SessionPayload",
    "SessionStatus",
    "TERMINAL_STATUSES",
    "UPLOAD_STATUSES",
    "empty_outputs",
    "ensure_source_video_kept",
    "existing_file",
    "find_clip",
    "is_superseded_clip",
    "session_clips",
    "session_video_path",
    "source_video",
    "source_video_in_use",
    "validate_session_payload",
]
