from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Query, Request, status

from app.api.dependencies import (
    EXPENSIVE_OPERATION,
    UPLOAD_ADMISSION,
    current_actor,
    get_container,
    require_upload_owner,
)
from app.api.errors import http_error
from app.core.exceptions import AppError
from app.domain.stitching import MAX_STITCH_PARTS
from app.schemas.uploads import (
    CompleteUploadRequest,
    DriveImportRequest,
    DriveResolveRequest,
    InitiateUploadRequest,
    OpenUploadBatchRequest,
)
from app.services.async_upload_service import VIDEO_EXTENSIONS
from app.services.container import AppContainer


router = APIRouter(prefix="/uploads", tags=["async uploads"])


# Declared before the "/{upload_id}" routes: a literal path segment must win
# over the id parameter, or "limits" would be read as an upload id.
@router.get("/limits")
async def get_upload_limits(container: AppContainer = Depends(get_container)) -> dict[str, object]:
    """What one upload may be, so the browser can vet files before sending any."""
    settings = container.settings
    return {
        "maxVideoBytes": settings.max_video_upload_bytes,
        "maxPdfBytes": settings.max_pdf_upload_bytes,
        "videoExtensions": sorted(VIDEO_EXTENSIONS),
        "maxConcurrentUploads": max(1, settings.max_concurrent_uploads_per_user),
        "maxBatchSize": max(2, settings.max_upload_batch_size),
        "maxStitchParts": MAX_STITCH_PARTS,
        "googleDrive": _google_drive_config(container),
    }


def _google_drive_config(container: AppContainer) -> dict[str, object]:
    """What the browser needs to sign in to Google and open the Picker. All of
    it is public by design (an OAuth client id, a referrer-restricted browser
    key, a project number); the server's own Drive key is never sent."""
    settings = container.settings
    if container.async_uploads.drive is None:
        return {"enabled": False}
    return {
        "enabled": True,
        "clientId": settings.google_oauth_client_id or None,
        "pickerApiKey": settings.google_picker_api_key or None,
        "appId": settings.google_cloud_project_number or None,
        "scope": settings.google_drive_oauth_scope,
    }


@router.post("/drive/resolve")
async def resolve_drive_reference(
    payload: DriveResolveRequest,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Describe the file a pasted Drive link names, or the files of a folder,
    with whether each can be imported. Reads metadata only."""
    try:
        return await container.async_uploads.resolve_drive(payload.reference, access_token=payload.accessToken)
    except Exception as error:
        raise http_error(error, fallback_message="Could not read that Google Drive link.") from error


@router.post("/batches", status_code=status.HTTP_201_CREATED, dependencies=[EXPENSIVE_OPERATION])
async def open_upload_batch(
    payload: OpenUploadBatchRequest,
    request: Request,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Reserve ``count`` initiates for one charge against the hourly budget;
    each initiate then names the batch in ``X-Upload-Batch``."""
    actor = current_actor(request)
    if actor is None:
        raise http_error(AppError("Authentication required.", status_code=401))
    try:
        batch = container.upload_batches.open(actor.user_id, payload.count)
    except Exception as error:
        raise http_error(error, fallback_message="Could not open the upload batch.") from error
    return {
        "batchId": batch.batch_id,
        "count": batch.count,
        "remaining": batch.remaining,
        "expiresAt": batch.expires_at,
    }


@router.post("/initiate", status_code=status.HTTP_201_CREATED, dependencies=[UPLOAD_ADMISSION])
async def initiate_upload(
    payload: InitiateUploadRequest,
    request: Request,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Reserve the session and its job. The signed-in account is recorded on
    the session as its creator — the answer to "who uploaded this?"."""
    try:
        return await container.async_uploads.initiate(payload, actor=current_actor(request))
    except Exception as error:
        raise http_error(error, fallback_message="Upload initiation failed.", not_found_message="Upload not found.") from error


@router.put("/{upload_id}/parts/{part_number}", dependencies=[Depends(require_upload_owner)])
async def put_upload_part(
    upload_id: str,
    request: Request,
    part_number: int = Path(ge=1, le=100_000),
    fileId: str | None = Query(None),
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    try:
        # Reject on the declared length *before* reading. `request.body()`
        # buffers the whole payload in memory, so checking the size only after
        # it has been read is no protection at all — a single oversized PUT
        # would exhaust the process before reaching the check. This is the
        # fast path; `MaxBodySizeMiddleware` (app/core/body_limit.py) is the
        # authoritative one — it counts bytes as they stream in, at this
        # route's own larger `part_max_bytes`, so a client that lies about or
        # omits Content-Length is caught too, not just one that declares
        # honestly.
        _reject_oversized_part(request, container.settings.upload_part_size_bytes)
        body = await request.body()
        if not body:
            raise AppError("Upload part body is required.", status_code=400)
        return await container.async_uploads.put_part(upload_id, fileId, part_number, body)
    except Exception as error:
        raise http_error(error, fallback_message="Upload part failed.", not_found_message="Upload not found.") from error


def _reject_oversized_part(request: Request, max_bytes: int) -> None:
    raw_length = request.headers.get("content-length")
    if raw_length is None:
        return
    try:
        declared = int(raw_length)
    except (TypeError, ValueError):
        raise AppError("Content-Length must be an integer.", status_code=400) from None
    if declared > max_bytes:
        raise AppError(
            f"Upload part exceeds the {max_bytes // (1024 * 1024)} MB part size limit.",
            status_code=413,
        )


@router.post(
    "/{upload_id}/files/{file_id}/import",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_upload_owner)],
)
async def import_upload_file(
    upload_id: str,
    file_id: str,
    payload: DriveImportRequest,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    """Fill one upload file from Google Drive: the server downloads it, so the
    user's own connection is out of the path. Progress is on
    ``GET /uploads/{id}`` (``files[].uploadedBytes`` and ``files[].import``)."""
    try:
        return await container.async_uploads.start_import(upload_id, file_id, payload)
    except Exception as error:
        raise http_error(error, fallback_message="Could not start the Google Drive import.", not_found_message="Upload not found.") from error


@router.get("/{upload_id}", dependencies=[Depends(require_upload_owner)])
async def get_upload_status(upload_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        return await container.async_uploads.status(upload_id)
    except Exception as error:
        raise http_error(error, fallback_message="Failed to load upload status.", not_found_message="Upload not found.") from error


@router.get("/{upload_id}/probe", dependencies=[Depends(require_upload_owner)])
async def probe_upload(upload_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    """An early read of the video's head while it uploads (advisory; see
    ``AsyncUploadService.probe_upload``). Bounded and cached, so it is not an
    expensive operation."""
    try:
        return await container.async_uploads.probe_upload(upload_id)
    except Exception as error:
        raise http_error(error, fallback_message="Upload probe failed.", not_found_message="Upload not found.") from error


@router.post("/{upload_id}/complete", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_upload_owner)])
async def complete_upload(
    upload_id: str,
    payload: CompleteUploadRequest | None = None,
    container: AppContainer = Depends(get_container),
) -> dict[str, object]:
    try:
        return await container.async_uploads.complete(upload_id, payload or CompleteUploadRequest())
    except Exception as error:
        raise http_error(error, fallback_message="Upload finalization failed.", not_found_message="Upload not found.") from error


@router.delete("/{upload_id}", dependencies=[Depends(require_upload_owner)])
async def abort_upload(upload_id: str, container: AppContainer = Depends(get_container)) -> dict[str, object]:
    try:
        return await container.async_uploads.abort(upload_id)
    except Exception as error:
        raise http_error(error, fallback_message="Upload abort failed.", not_found_message="Upload not found.") from error
