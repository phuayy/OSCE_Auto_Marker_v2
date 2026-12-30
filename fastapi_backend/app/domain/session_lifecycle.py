import math
from typing import Any

from app.core.utils import runtime_seconds, utc_now_iso
from app.domain.enums import ClipExportStatus, PipelineStep, StepStatus
from app.domain.sessions import JOB_DRIVEN_STATUSES, LIVE_CLIP_EXPORT_STATUSES, SessionStatus


def fail_session(session: dict, message: str, *, expected_status: SessionStatus | None = None) -> bool | None:
    if expected_status is not None and session.get("status") != expected_status:
        return False
    _end_run(session, SessionStatus.FAILED, message)
    return None


def cancel_session(session: dict, message: str) -> bool | None:
    """End the run a cancelled job was driving.

    Only a session still in a job-driven status moves: one another actor has
    already settled (an aborted or expired upload, a run that finished before
    the cancel landed) keeps its own outcome.
    """
    if session.get("status") not in JOB_DRIVEN_STATUSES:
        return False
    _end_run(session, SessionStatus.CANCELLED, message)
    return None


def fail_clip_export(session: dict, message: str, *, job_id: str | None = None) -> bool | None:
    """End an export nobody will run any more: ``clipExport`` ``failed`` with
    ``message``. Only a record still ``queued``/``running`` moves, so a result
    that landed meanwhile is never overwritten. The session's own status and
    its clip list are untouched: the drafts are still a valid split.

    ``job_id`` names the job being ended. A record attached to another job is
    a newer export's (once the old job is terminal the session is unoccupied,
    so a new export may already have written its plan) and is left alone. A
    record with no job attached yet is ended: if it is a newer request's, its
    own job's start writes ``running`` again."""
    export = session.get("clipExport")
    if not isinstance(export, dict) or str(export.get("status")) not in LIVE_CLIP_EXPORT_STATUSES:
        return False
    attached = export.get("jobId")
    if job_id is not None and attached and str(attached) != str(job_id):
        return False
    export.update({"status": ClipExportStatus.FAILED, "phase": None, "endedAt": utc_now_iso(), "error": message})
    return None


def _end_run(session: dict, status: SessionStatus, message: str) -> None:
    session["status"] = status
    session["error"] = message
    pipeline = session.setdefault("pipeline", {})
    pipeline["endedAt"] = utc_now_iso()
    if pipeline.get("startedAt"):
        pipeline["runtimeSeconds"] = runtime_seconds(pipeline["startedAt"], pipeline["endedAt"])


# The standard pipeline's step order, used only to rank steps against one
# another (see ``step_rank``). ``whisperx`` is listed for documentation's own
# sake — it is the legacy alias of ``transcription`` and is remapped onto that
# same rank in ``_STEP_RANK_OVERRIDES`` below, never given a rank of its own.
# Segmentation steps (auto-crop's own job, never run alongside the standard
# sequence) rank after every standard step.
PIPELINE_STEP_ORDER: tuple[str, ...] = (
    PipelineStep.STITCHING,
    PipelineStep.AUDIO_EXTRACTION,
    PipelineStep.WHISPERX,
    PipelineStep.TRANSCRIPTION,
    PipelineStep.TRANSCRIPT_NORMALIZATION,
    PipelineStep.LLM_PREPROCESS,
    PipelineStep.AUDIO_PROFESSIONALISM,
    PipelineStep.COMMUNICATION_SCORING,
    PipelineStep.CONTENT_SCORING,
    PipelineStep.ASSESSMENT_PERSISTENCE,
    PipelineStep.PERSON_DETECTION,
    PipelineStep.BELL_DETECTION,
)

# ``whisperx`` must sort exactly where ``transcription`` does — a session
# recorded before the transcription router shipped, and one processed since,
# have to compare equal so neither reads as "more advanced" than the other.
_STEP_RANK_OVERRIDES: dict[str, int] = {
    PipelineStep.WHISPERX: PIPELINE_STEP_ORDER.index(PipelineStep.TRANSCRIPTION),
}


def step_rank(step: str) -> int:
    """Where ``step`` sits in the standard pipeline order; higher = later.

    A step name this build does not recognise ranks after everything else
    (rather than raising) so an unknown key cannot crash progress projection —
    it simply never wins "most advanced".
    """
    if step in _STEP_RANK_OVERRIDES:
        return _STEP_RANK_OVERRIDES[step]
    try:
        return PIPELINE_STEP_ORDER.index(step)
    except ValueError:
        return len(PIPELINE_STEP_ORDER)


def running_steps(pipeline: dict[str, Any]) -> list[str]:
    """Step names currently ``running``, ascending by :func:`step_rank`."""
    steps = pipeline.get("steps")
    if not isinstance(steps, dict):
        return []
    names = [
        name
        for name, state in steps.items()
        if isinstance(state, dict) and state.get("status") == StepStatus.RUNNING
    ]
    names.sort(key=step_rank)
    return names


def sync_current_step(pipeline: dict[str, Any]) -> None:
    """Derive ``currentStep``/``stepProgress`` from ``steps`` — the *only* place
    the two scalars are written.

    ``PARALLEL_SCORING`` runs the content and communication branches at once,
    so more than one step can be ``running`` simultaneously. Before this, each
    branch's own step-transition code set ``currentStep``/``stepProgress``
    directly, which meant whichever branch wrote last decided the label, while
    ``record_progress`` kept writing the *other* branch's percentage into the
    same slot — the card could show "Scoring communication" carrying the
    content branch's number, and the bar would drop to a bare "Processing"
    the moment either branch finished, even though the other was still
    running. Deriving both scalars from ``steps`` in one place makes that
    combination structurally impossible: ``currentStep`` is always the most
    advanced (highest-rank) step that is actually running, and
    ``stepProgress`` is always *that* step's own recorded reading.

    ``currentStep`` becomes ``None`` only when nothing is running — completing
    the current step while a less-advanced one is still running hands the
    label to that other step instead of clearing it.
    """
    running = running_steps(pipeline)
    if not running:
        pipeline["currentStep"] = None
        pipeline["stepProgress"] = None
        return
    current = running[-1]
    pipeline["currentStep"] = current
    state = (pipeline.get("steps") or {}).get(current)
    progress = state.get("progress") if isinstance(state, dict) else None
    pipeline["stepProgress"] = progress if isinstance(progress, int | float) else None


def set_step_state(
    session: dict[str, Any],
    step: str,
    status: str,
    *,
    now: str,
    metadata: dict[str, Any] | None = None,
    error: Exception | str | None = None,
) -> None:
    """Move ``pipeline.steps[step]`` to ``status`` on ``session`` (in place).

    The one writer of a step's state, shared by the pipeline and the other jobs
    that report a step (``stitch_recording``). Always applied through a session
    mutator, so it replays on whatever row is current.
    """
    step = PipelineStep(step)
    status = StepStatus(status)
    pipeline = session.setdefault("pipeline", {})
    steps = pipeline.setdefault("steps", {})
    current = dict(steps.get(step) or {})
    current["status"] = status
    current["updatedAt"] = now

    if status == StepStatus.RUNNING:
        current.setdefault("startedAt", now)
        current.pop("endedAt", None)
        current.pop("runtimeSeconds", None)
        # A fresh step starts with no progress reading; a stale one from
        # the previous step would otherwise be projected onto this one.
        current.pop("progress", None)
    elif status in {StepStatus.COMPLETED, StepStatus.FAILED, StepStatus.SKIPPED}:
        current.setdefault("startedAt", now)
        current["endedAt"] = now
        current["runtimeSeconds"] = runtime_seconds(str(current["startedAt"]), now)

    if metadata is not None:
        current_metadata = current.get("metadata") if isinstance(current.get("metadata"), dict) else {}
        current_metadata.update(metadata)
        current["metadata"] = current_metadata

    if error is not None:
        current["error"] = str(error) or type(error).__name__
    elif status in {StepStatus.RUNNING, StepStatus.COMPLETED, StepStatus.SKIPPED}:
        current.pop("error", None)

    steps[step] = current
    # currentStep/stepProgress are a projection of `steps`, never set by
    # hand: under PARALLEL_SCORING two branches can be running at once,
    # and deriving both scalars here — instead of each caller poking them
    # — is what keeps the card from ever pairing one step's name with
    # another step's percentage. See sync_current_step's docstring.
    sync_current_step(pipeline)


def record_progress(session: dict, step: str, percent: float, *, tracked_step: bool) -> bool | None:
    """Persist a live completion percentage for a running step.

    A *tracked* step (the standard pipeline, one entry in ``pipeline.steps``)
    always records its own reading on ``steps[step]["progress"]`` regardless
    of which step is currently labelling the card — a background branch keeps
    its number even while it is not "current" — but only copies that reading
    into ``pipeline.stepProgress`` (the scalar the card actually renders)
    when ``step`` is the one ``sync_current_step`` has chosen as current. An
    *untracked* step (auto-crop's segmentation steps, which do not appear in
    ``steps``) keeps the pre-existing behaviour: it writes ``stepProgress``
    directly, gated on being the session's ``currentStep``.
    """
    if not math.isfinite(percent):
        return False
    pipeline = session.setdefault("pipeline", {})
    state = (pipeline.get("steps") or {}).get(step)
    if tracked_step:
        if not isinstance(state, dict) or state.get("status") != StepStatus.RUNNING:
            return False
    elif pipeline.get("currentStep") != step:
        return False
    percent = min(100.0, max(0.0, percent))
    if tracked_step:
        state["progress"] = percent
        if pipeline.get("currentStep") == step:
            pipeline["stepProgress"] = percent
    else:
        pipeline["stepProgress"] = percent
    return None
