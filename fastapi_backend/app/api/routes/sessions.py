from __future__ import annotations

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse

from app.api.dependencies import (
    EXPENSIVE_OPERATION,
    charge_expensive_operation,
    current_actor,
    get_auth_payload,
    get_container,
    require_session_owner,
)
from app.api.errors import http_error
from app.core.rate_limit import Charge
from app.domain.actors import Actor
from app.domain.session_filters import SessionListFilter
from app.domain.sessions import session_video_path
from app.schemas.sessions import (
    AssessClipsRequest,
    BulkSessionsRequest,
    CommunicationRubricChoiceRequest,
    ManualClipsRequest,
    RecropClipRequest,
    RenameClipRequest,
    RenameSessionRequest,
    RescoreClipsRequest,
    RescoreRequest,
)
from app.schemas.uploads import RedetectRequest
from app.services.container import AppContainer
from app.services.rubric_service import RubricVersionNotFound

router = APIRouter(prefix="/sessions", tags=["sessions"])


@router.get("")
async def list_sessions(
    limit: int = Query(200, ge=1, le=200),
    cursor: str | None = Query(None, max_length=512),
    parent_session_id: str | None = Query(None, alias="parentSessionId", max_length=36),
    roots_only: bool = Query(False, alias="rootsOnly"),
    search: str | None = Query(None, alias="q"),
    statuses: list[str] = Query(default_factory=list, alias="status"),
    created_by: str | None = Query(None, alias="createdBy", max_length=36),
    workflow: str | None = Query(None),
    actor: Actor | None = Depends(current_actor),
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    if created_by == "me":
        if actor is None:
            raise HTTPException(status_code=401, detail="Authentication required.")
        created_by = actor.user_id
    try:
        filters = SessionListFilter.parse(search=search, statuses=statuses, created_by=created_by, workflow=workflow)
        return await container.sessions.list_page(
            limit=limit, cursor=cursor, parent_session_id=parent_session_id, roots_only=roots_only, filters=filters,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/run-estimates")
async def run_estimates(container: AppContainer = Depends(get_container)) -> dict[str, object]:
    """Usual step lengths, the runs in flight and the slots they share: what
    the dashboard's finish estimates are computed from (any signed-in user)."""
    return await container.sessions.run_estimates()


@router.post("/bulk")
async def bulk_sessions(
    payload: BulkSessionsRequest,
    request: Request,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Apply one action to up to 100 sessions; each answers for itself (always 200).

    Not behind ``require_session_owner`` (there is no ``{session_id}`` to read):
    the creator-or-admin gate runs per item inside the service. An action that
    spends the expensive-operation budget spends one unit for the request,
    after validation, and gives it back when no item was admitted — a request
    that queued nothing did no work.
    """
    try:
        plan = container.session_bulk.prepare(payload.action, payload.session_ids, payload.options)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    charge = charge_expensive_operation(request, container) if plan.charges_budget else None
    try:
        response = await container.session_bulk.run(plan, current_actor(request))
    except Exception:
        if charge is not None:
            charge.refund()
        raise
    if charge is not None and response.summary.ok == 0:
        charge.refund()
    return response.model_dump(by_alias=True, exclude_none=True)


@router.patch("/{session_id}/name", dependencies=[Depends(require_session_owner)])
async def rename_session(
    session_id: str,
    payload: RenameSessionRequest,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    try:
        session, result = await container.sessions.rename_session_detailed(session_id, payload.name)
        return {
            "session": container.sessions.public_session(session),
            "renamedChildren": [{"id": child_id, "name": new} for child_id, _old, new in result.renamed_children],
        }
    except Exception as error:
        raise http_error(error, fallback_message="Failed to rename session.", not_found_message="Session not found.") from error


@router.get("/{session_id}")
async def get_session(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        session = await container.sessions.read(session_id)
        # Generate the browser subtitle track (VTT file + in-memory metadata) for
        # the response, but do NOT persist from this read path: the worker may be
        # mid-processing and a write from a stale read here would clobber its
        # concurrent status/pipeline updates (lost update). The VTT file is written
        # to disk by ensure_session_subtitle_track and is regenerated cheaply.
        await container.media.ensure_session_subtitle_track(session)
        return {"session": container.sessions.public_session(session)}
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Session not found.") from error
    except Exception as error:
        # A subtitle-generation or serialization failure is NOT a missing
        # session — masking it as 404 sends the client down the wrong path.
        raise http_error(error, fallback_message="Failed to load session.", not_found_message="Session not found.") from error


@router.delete("/{session_id}", dependencies=[Depends(require_session_owner)])
async def delete_session(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        return await container.session_maintenance.delete_session(session_id)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Session not found.") from error
    except Exception as error:
        raise http_error(error, fallback_message="Failed to delete session.", not_found_message="Session not found.") from error


@router.post("/{session_id}/rerun", dependencies=[Depends(require_session_owner), EXPENSIVE_OPERATION])
async def rerun_session(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        return await container.session_maintenance.rerun_session(session_id)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Session not found.") from error
    except Exception as error:
        raise http_error(error, fallback_message="Failed to re-run session.", not_found_message="Session not found.") from error


@router.post(
    "/{session_id}/rescore",
    status_code=202,
    dependencies=[Depends(require_session_owner), EXPENSIVE_OPERATION],
)
async def rescore_session(
    session_id: str,
    payload: RescoreRequest,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Redo the chosen scoring branches on the transcript already on disk.

    The cheap alternative to ``/rerun``: no transcription, so it is what to
    offer after a rubric edit or a change of scoring model. Answers 202 with the
    session already ``queued`` and its job.
    """
    try:
        return await container.session_maintenance.rescore_session(
            session_id,
            frozenset(payload.branches),
            communication_rubric_version_id=payload.communication_rubric_version_id,
        )
    except Exception as error:
        raise http_error(error, fallback_message="Failed to re-score session.", not_found_message="Session not found.") from error


@router.post(
    "/{session_id}/clips/rescore",
    status_code=202,
    dependencies=[Depends(require_session_owner)],
)
async def rescore_clips(
    session_id: str,
    payload: RescoreClipsRequest,
    container: AppContainer = Depends(get_container),
    charge: Charge = EXPENSIVE_OPERATION,
) -> dict[str, object]:
    """Re-score a long recording's clip assessments as **one** admission, like
    ``/clips/assess``: marking a cohort is one action against the hourly
    budget, and each clip is answered on its own in ``results[]``. A batch in
    which every clip was refused queued nothing and gives its unit back."""
    try:
        result = await container.session_maintenance.rescore_clips(
            session_id,
            frozenset(payload.branches),
            payload.clip_ids,
            communication_rubric_version_id=payload.communication_rubric_version_id,
        )
    except Exception as error:
        raise http_error(error, fallback_message="Clips could not be re-scored.", not_found_message="Session not found.") from error
    if not any(item.get("ok") for item in result["results"]):
        charge.refund()
    return result


@router.get("/{session_id}/transcript")
async def get_transcript(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        session = await container.sessions.read(session_id)
        # Read path: generate the subtitle track for the response without
        # persisting, to avoid clobbering concurrent worker writes (see
        # get_session above).
        await container.media.ensure_session_subtitle_track(session)
        transcript = await container.sessions.read_output_payload(session, "transcript")
        return {"session": container.sessions.public_session(session), "transcript": transcript}
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error) or "Session or transcript not found.") from error


@router.get("/{session_id}/scores")
async def get_scores(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        session = await container.sessions.read(session_id)
        scores = await container.sessions.read_output_payload(session, "scores")
        return {"session": container.sessions.public_session(session), "scores": scores}
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error) or "Session or scores not found.") from error


@router.get("/{session_id}/audio-professionalism")
async def get_audio_professionalism(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        session = await container.sessions.read(session_id)
        payload = await container.sessions.read_output_payload(session, "audioProfessionalism")
        return {"session": container.sessions.public_session(session), "audioProfessionalism": payload}
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error) or "Session or audio professionalism output not found.") from error


@router.get("/{session_id}/communication-scores")
async def get_communication_scores(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        session = await container.sessions.read(session_id)
        payload = await container.sessions.read_output_payload(session, "communicationScores")
        return {"session": container.sessions.public_session(session), "communicationScores": payload}
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error) or "Session or communication scores not found.") from error


@router.get("/{session_id}/clip-summaries")
async def get_clip_summaries(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        return await container.clips.clip_summaries(session_id)
    except Exception as error:
        raise http_error(error, fallback_message="Failed to aggregate clip summaries.", not_found_message="Session not found.") from error


@router.get("/{session_id}/video-duration")
async def get_video_duration(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    """The source video's length in seconds, measured by ffprobe on the server.

    The clip timeline used to learn the duration only from the browser's
    ``<video>`` element, so a source the browser cannot decode (HEVC video,
    mu-law audio) left Export clips disabled even though ffmpeg reads the
    file fine. The workspace asks here as a fallback. A duration already
    recorded on ``files.video.media`` is answered without running ffprobe.
    Read-only: nothing is written back to the session.
    """
    try:
        session = await container.sessions.read(session_id)
        media = ((session.get("files") or {}).get("video") or {}).get("media") or {}
        recorded = media.get("durationSeconds") if isinstance(media, dict) else None
        if isinstance(recorded, (int, float)) and recorded > 0:
            return {"durationSeconds": float(recorded)}
        session = await container.storage.prepare_session_sources(session)
        video_path = session_video_path(session)
        duration = await container.media.get_video_duration_seconds(video_path)
        return {"durationSeconds": duration}
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Session not found.") from error
    except RuntimeError as error:
        raise HTTPException(status_code=422, detail="Could not read the video's duration.") from error
    except Exception as error:
        raise http_error(error, fallback_message="Failed to read video duration.", not_found_message="Session not found.") from error


@router.get("/{session_id}/events")
async def session_events(
    session_id: str, request: Request, container: AppContainer = Depends(get_container)
) -> StreamingResponse:
    if not container.settings.session_sse_enabled:
        raise HTTPException(
            status_code=410,
            detail="Per-session event streaming is disabled. Poll session status and fetch artifacts separately.",
        )
    try:
        await container.sessions.read(session_id)
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Session not found.") from error
    stream = await container.events.connect(session_id)
    return StreamingResponse(
        container.auth.guard_stream(get_auth_payload(request) or {}, stream),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# Work on a stored session is queued, never run in the request. The three
# routes below answer 202 with the session (already ``queued``) and the job;
# the session card gauges progress from the list poll and unlocks on a
# terminal status. Running a pipeline inside a handler held the connection
# for as long as transcription took, and a restart mid-way left the session
# ``processing`` with no job row for startup recovery to find.


@router.post("/{session_id}/auto-crop", status_code=202, dependencies=[Depends(require_session_owner), EXPENSIVE_OPERATION])
async def auto_crop_session(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        return await container.session_maintenance.start_auto_crop(session_id)
    except Exception as error:
        raise http_error(error, fallback_message="Auto-crop could not be queued.", not_found_message="Session not found.") from error


@router.post("/{session_id}/redetect", status_code=202, dependencies=[Depends(require_session_owner), EXPENSIVE_OPERATION])
async def redetect_session(
    session_id: str, body: RedetectRequest, container: AppContainer = Depends(get_container)
) -> dict[str, object]:
    """Re-run a long recording's segmentation with new detection settings (202)."""
    try:
        return await container.session_maintenance.redetect_session(session_id, body.session_fields())
    except Exception as error:
        raise http_error(error, fallback_message="Detection could not be queued.", not_found_message="Session not found.") from error


@router.post("/{session_id}/process", status_code=202, dependencies=[Depends(require_session_owner), EXPENSIVE_OPERATION])
async def process_session(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        return await container.session_maintenance.start_processing(session_id)
    except Exception as error:
        raise http_error(error, fallback_message="Processing could not be queued.", not_found_message="Session not found.") from error


@router.post("/{session_id}/prepare-media", status_code=202, dependencies=[Depends(require_session_owner), EXPENSIVE_OPERATION])
async def prepare_session_media(session_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    """Queue the job that gives this session's video a poster frame, its
    duration and, when the browser cannot decode the original, a playable
    copy. 202: the copy is written afterwards; poll ``files.video.media``."""
    try:
        return await container.session_maintenance.request_media_preparation(session_id)
    except Exception as error:
        raise http_error(error, fallback_message="Video preparation could not be queued.", not_found_message="Session not found.") from error


@router.put("/{session_id}/case-study", dependencies=[Depends(require_session_owner)])
async def replace_case_study(
    session_id: str,
    case_study: UploadFile | None = File(None, alias="caseStudy"),
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Replace the case study (rubric PDF) of a session that has not been
    marked, without uploading the recording again. No compute, so it spends no
    expensive-operation budget; the body cap is set per route in ``main.py``."""
    if case_study is None:
        raise HTTPException(status_code=400, detail="The caseStudy PDF file is required.")
    try:
        session = await container.case_study.replace(session_id, case_study)
    except Exception as error:
        raise http_error(error, fallback_message="The case study could not be replaced.", not_found_message="Session not found.") from error
    return {"session": container.sessions.public_session(session)}


@router.put("/{session_id}/communication-rubric", dependencies=[Depends(require_session_owner)])
async def choose_communication_rubric(
    session_id: str,
    payload: CommunicationRubricChoiceRequest,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Pin the communication rubric version a session that has not been marked
    is marked against. No compute, so it spends no expensive-operation budget."""
    try:
        session = await container.communication_rubric_choice.choose(session_id, payload.versionId)
    except RubricVersionNotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except Exception as error:
        raise http_error(
            error,
            fallback_message="The communication rubric could not be changed.",
            not_found_message="Session not found.",
        ) from error
    return {"session": container.sessions.public_session(session)}


@router.post("/{session_id}/clips/manual", status_code=202, dependencies=[Depends(require_session_owner), EXPENSIVE_OPERATION])
async def create_manual_clips(
    session_id: str,
    payload: ManualClipsRequest,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Record a clip-export plan and queue the export job.

    202, not 200: the response carries the draft segmentation and a job id, and
    the MP4s are cut afterwards. Cutting them here would hold the connection for
    minutes on a long recording and lose everything on a restart. Poll the
    session's ``clipExport`` for progress.
    """
    try:
        return await container.clips.request_clip_export(
            session_id, payload.boundaries, payload.labels, payload.kinds
        )
    except Exception as error:
        raise http_error(error, fallback_message="Manual clip split failed.", not_found_message="Session not found.") from error


@router.post("/{session_id}/clips/{clip_id}/recrop", status_code=202, dependencies=[Depends(require_session_owner)])
async def recrop_clip(
    session_id: str,
    clip_id: str,
    payload: RecropClipRequest,
    response: Response,
    container: AppContainer = Depends(get_container),
    charge: Charge = EXPENSIVE_OPERATION,
) -> dict[str, object]:
    """Move a clip's boundaries and queue the job that re-cuts its MP4.

    202, not 200: the response carries the clip as a draft with its new range
    and a job id; the MP4 is cut afterwards by the same ``export_clips`` job a
    full split uses. Cutting it here held the connection for minutes on a long
    station and lost the work on a restart. Poll the session's ``clipExport``
    for progress.

    A clip that was never exported has no cut to replace: only its range moves,
    nothing is queued (``job`` is null) and the answer is 200 — the MP4 is cut
    by the next "Export clips". That answer queues no work, so it gives back
    its unit; the export that later cuts it is charged.
    """
    try:
        result = await container.clips.request_clip_recrop(session_id, clip_id, payload.start, payload.end)
    except Exception as error:
        raise http_error(error, fallback_message="Recrop failed.", not_found_message="Session not found.") from error
    if result.get("job") is None:
        response.status_code = 200
        charge.refund()
    return result


@router.post("/{session_id}/clips/assess", status_code=202, dependencies=[Depends(require_session_owner)])
async def assess_clips(
    session_id: str,
    payload: AssessClipsRequest,
    request: Request,
    container: AppContainer = Depends(get_container),
    charge: Charge = EXPENSIVE_OPERATION,
) -> dict[str, object]:
    """Queue every named clip's assessment as **one** admission.

    "Run selected" used to send one ``/clips/{clipId}/assess`` per clip, and
    each was charged against the account's hourly expensive-operation budget
    (``RATE_LIMIT_RERUN_PER_HOUR``, default 10) — so selecting a 15-student
    recording queued the first 10 and the rest came back 429. The budget is an
    abuse guard on *actions*; marking a cohort is one action. The GPU lease and
    the job queue still decide how many clips actually run at once.

    Each clip is answered on its own (``results[]``, in request order): one
    clip with a missing file must not stop the rest of the cohort. A batch in
    which every clip was refused admitted nothing, so it gives its unit back
    like any other refused request.
    """
    try:
        result = await container.clips.assess_clips(session_id, payload.clip_ids, actor=current_actor(request))
    except Exception as error:
        raise http_error(error, fallback_message="Clip assessments could not be queued.", not_found_message="Session not found.") from error
    if not result["queued"]:
        charge.refund()
    return result


@router.post("/{session_id}/clips/{clip_id}/assess", status_code=202, dependencies=[Depends(require_session_owner), EXPENSIVE_OPERATION])
async def assess_clip(
    session_id: str,
    clip_id: str,
    request: Request,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Create the clip's child session and queue its assessment.

    Always deferred: the former ``?defer`` switch is accepted and ignored so
    older clients keep working, but nothing scores inside the request any more.
    The child records the signed-in account as its creator.
    """
    try:
        return await container.clips.assess_clip(session_id, clip_id, actor=current_actor(request))
    except Exception as error:
        raise http_error(error, fallback_message="Clip assessment could not be queued.", not_found_message="Session not found.") from error


@router.patch("/{session_id}/clips/{clip_id}", dependencies=[Depends(require_session_owner)])
async def rename_clip(
    session_id: str,
    clip_id: str,
    payload: RenameClipRequest,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    try:
        return await container.clips.rename_clip(session_id, clip_id, payload.label)
    except Exception as error:
        raise http_error(error, fallback_message="Failed to rename clip.", not_found_message="Session not found.") from error
