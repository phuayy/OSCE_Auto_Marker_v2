"""Persisted and API vocabulary. Values remain compatible with existing records."""

from enum import StrEnum


class PipelineStep(StrEnum):
    WHISPERX = "whisperx"
    AUDIO_EXTRACTION = "audio_extraction"
    TRANSCRIPTION = "transcription"
    TRANSCRIPT_NORMALIZATION = "transcript_normalization"
    LLM_PREPROCESS = "llm_preprocess"
    AUDIO_PROFESSIONALISM = "audio_professionalism"
    COMMUNICATION_SCORING = "communication_scoring"
    CONTENT_SCORING = "content_scoring"
    ASSESSMENT_PERSISTENCE = "assessment_persistence"
    PERSON_DETECTION = "person_detection"
    BELL_DETECTION = "bell_detection"
    # Joining an upload's ordered recordings into the one video the session is
    # marked from (``stitch_recording``); runs before any other step.
    STITCHING = "stitching"


class StepStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class UploadStatus(StrEnum):
    INITIATED = "initiated"
    UPLOADING = "uploading"
    ASSEMBLING = "assembling"
    COMMITTED = "committed"
    FAILED = "failed"
    ABORTED = "aborted"
    EXPIRED = "expired"


class WebhookDeliveryStatus(StrEnum):
    """How one attempt to deliver a webhook went (``webhook_deliveries.status``)."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"


class DriveImportStatus(StrEnum):
    """Where a server-side fetch of one upload file from Google Drive stands
    (``files[].import.status`` on an upload record)."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class ClipExportStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ClipExportPhase(StrEnum):
    """Which part of a running export the job is in, on ``session.clipExport.phase``.

    ``preparing_source`` is the wait for the one browser-playable copy a clip of
    an undecodable camera format is cut from (it may be transcoding); ``cutting``
    is the per-clip crop loop.
    """

    PREPARING_SOURCE = "preparing_source"
    CUTTING = "cutting"


class ClipExportScope(StrEnum):
    """How much of a session's clip list one export job cuts.

    ``plan`` is a whole split — every session clip in the current plan, which
    is what "Export clips" queues. ``clip`` is a re-cut of individual clips
    whose boundaries changed after the split; it runs through the same job so
    a recrop is durable, resumable and gauged exactly like an export, but the
    editor keeps its selection instead of being handed a fresh clip list.
    """

    PLAN = "plan"
    CLIP = "clip"


class MediaPreparationStatus(StrEnum):
    """Where a session's ``files.video.media`` record is: the ``prepare_media``
    job that probes the source, grabs a poster frame and writes a
    browser-playable copy when the source needs one."""

    QUEUED = "queued"
    RUNNING = "running"
    READY = "ready"
    FAILED = "failed"


class UploadProbeStatus(StrEnum):
    """What ``GET /api/uploads/{id}/probe`` can say about a video that is still
    arriving: nothing yet, a verdict, no verdict (the head alone is not enough,
    or this backend cannot read one), or that the upload has since committed."""

    PENDING = "pending"
    READY = "ready"
    INCONCLUSIVE = "inconclusive"
    UNAVAILABLE = "unavailable"
    COMPLETE = "complete"


class UploadProbeWarning(StrEnum):
    """Findings the early probe raises about a video's head, as codes the
    browser words itself."""

    NO_VIDEO_STREAM = "no_video_stream"
    NO_AUDIO_STREAM = "no_audio_stream"
    MULTIPLE_AUDIO_STREAMS = "multiple_audio_streams"
    WILL_CONVERT = "will_convert"
    ROTATED = "rotated"


class StitchMethod(StrEnum):
    """How an upload's recordings were joined into one video: their streams
    copied end to end (``copy``, seconds of disk time, possible only when every
    part was encoded alike) or decoded and encoded again as one (``reencode``)."""

    COPY = "copy"
    REENCODE = "reencode"


class PlaybackStep(StrEnum):
    """The cheapest step that makes a file play in a browser: as it is
    (``direct``), the same streams in an MP4 (``remux``), the video kept and
    only the audio re-encoded (``audio``), or a full re-encode (``transcode``)."""

    DIRECT = "direct"
    REMUX = "remux"
    AUDIO = "audio"
    TRANSCODE = "transcode"


class MediaPreparationStage(StrEnum):
    """What a running ``prepare_media`` job is doing, as ``media.stage`` says it
    (null when the job is not running)."""

    PROBING = "probing"
    POSTER = "poster"
    CONVERTING = "converting"


class AssessmentResultStatus(StrEnum):
    """Status of one scorer's row in ``assessment_results`` — a vocabulary of
    its own, not ``SessionStatus``/``StepStatus``: by the time a scorer's
    output reaches ``AssessmentService``, the step that produced it has
    already succeeded, so today this only ever takes one value."""

    COMPLETED = "completed"


class TaskType(StrEnum):
    PROCESS_SESSION = "process_session"
    AUTO_CROP = "auto_crop"
    EXPORT_CLIPS = "export_clips"
    PREPARE_MEDIA = "prepare_media"
    STITCH_RECORDING = "stitch_recording"


class JobLane(StrEnum):
    """Which pool of local worker slots a task type runs in.

    ``main`` is the pipeline work (``JOB_WORKER_CONCURRENCY`` slots); ``media``
    is the side task that prepares a video for the browser, which must never
    wait behind — or take a slot from — a scoring run. A local-backend concept:
    Hatchet bounds its workers through their own slots.
    """

    MAIN = "main"
    MEDIA = "media"


class Workflow(StrEnum):
    STANDARD = "standard"
    LONG = "long"


class SegmentationMethod(StrEnum):
    BELLS = "bells"
    PERSON = "person"


class ClipKind(StrEnum):
    SESSION = "session"
    INTERMISSION = "intermission"


class UploadFileKind(StrEnum):
    VIDEO = "video"
    CASE_STUDY = "caseStudy"


class ScoringBranch(StrEnum):
    """A scoring branch a re-score may redo (``POST /sessions/{id}/rescore``).

    Audio professionalism is deliberately not a branch: it is a pure function
    of the audio and the transcript, neither of which a re-score changes (a
    rubric edit or a different scoring model only affects the two LLM-marked
    branches), so a re-score always keeps it.
    """

    CONTENT = "content"
    COMMUNICATION = "communication"


class RescoreCode(StrEnum):
    """Why one session of a re-score did or did not get queued: the stable
    ``code`` on each ``results[]`` entry of ``POST /sessions/{id}/clips/rescore``,
    which the browser summarises by instead of reading the message."""

    OK = "ok"
    IN_FLIGHT = "in_flight"
    NO_TRANSCRIPT = "no_transcript"
    NOT_ASSESSED = "not_assessed"
    NOT_FOUND = "not_found"
    NOT_RESCORABLE = "not_rescorable"
    FAILED = "failed"


class ScoreDisplay(StrEnum):
    """How the screens present a score: a share of the maximum, or the points
    themselves. A per-account display preference (see CLAUDE.md "Two-tier
    settings"); nothing stored about a session depends on it."""

    PERCENT = "percent"
    RAW = "raw"


class OutputKey(StrEnum):
    AUDIO = "audio"
    WHISPERX_JSON = "whisperxJson"
    TRANSCRIPT = "transcript"
    SUBTITLE = "subtitle"
    SUBTITLE_TRACK = "subtitleTrack"
    AUDIO_PROFESSIONALISM = "audioProfessionalism"
    COMMUNICATION_SCORES = "communicationScores"
    VIDEO_CLIPS = "videoClips"
    SCORES = "scores"


class PlaybackEncoder(StrEnum):
    """Which encoder writes a browser copy. ``auto`` is a setting, not an
    encoder: the selector resolves it to one of the other two. Server-side only."""

    AUTO = "auto"
    LIBX264 = "libx264"
    H264_NVENC = "h264_nvenc"
