from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.config import Settings
from app.core.exceptions import AppError, is_retryable_failure
from app.core.locks import KeyedLocks
from app.core.tasks import BackgroundTaskRegistry
from app.core.utils import parse_iso, utc_now_iso
from app.domain.actors import PROVENANCE_KEY, Actor
from app.domain.case_study import case_study_file_meta, committed_file_meta
from app.domain.communication_rubric_choice import SESSION_KEY
from app.domain.drive_reference import parse_drive_reference
from app.domain.enums import DriveImportStatus, TaskType, UploadFileKind, UploadProbeStatus, UploadStatus
from app.domain.session_lifecycle import fail_session
from app.domain.sessions import SessionStatus, empty_outputs, task_type_for_workflow
from app.pipeline.media import MediaPipeline
from app.repositories.corpus_repository import CorpusRepository
from app.repositories.upload_repository import UploadRepository
from app.repositories.video_repository import VideoRepository
from app.schemas.uploads import CompleteUploadRequest, DriveImportRequest, InitiateUploadRequest
from app.services.artifact_service import ensure_case_study_declaration, ensure_pdf_file
from app.services.event_service import EventService
from app.services.google_drive import DriveFile, GoogleDriveClient
from app.services.ingest_followon import queue_follow_on_jobs
from app.services.job_queue_service import JobQueueService
from app.services.rubric_asset_service import RubricAssetService
from app.services.rubric_service import RubricService, RubricVersionNotFound
from app.services.session_service import SessionService
from app.services.upload_probe import HEAD_MAX_BYTES, ProbeVerdict, UploadHeadProber, facts_from_media
from app.storage import ObjectStorage
from app.storage.base import find_upload_file

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}

# How often, at most, a running transfer's byte count is mirrored onto the
# session row. The browser renders upload progress from its own tracker; the
# server copy exists for other tabs and for the record. Mirroring every part
# made a 2 GB upload 256 whole-document session writes, each evicting the
# session-index cache. The mirror always lands when a file finishes.
SESSION_UPLOAD_MIRROR_INTERVAL_SECONDS = 5.0


class AsyncUploadService:
    def __init__(
        self,
        settings: Settings,
        repository: UploadRepository,
        sessions: SessionService,
        storage: ObjectStorage,
        jobs: JobQueueService,
        media: MediaPipeline,
        events: EventService,
        rubric_assets: RubricAssetService,
        videos: VideoRepository,
        corpora: CorpusRepository | None = None,
        drive: GoogleDriveClient | None = None,
        rubrics: RubricService | None = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.sessions = sessions
        self.storage = storage
        self.jobs = jobs
        self.media = media
        self.events = events
        self.rubric_assets = rubric_assets
        self.videos = videos
        self.corpora = corpora
        self.rubrics = rubrics
        # One lock per upload id. The upload record is a JSON file rewritten on
        # every part, so two parts of the same upload must never interleave
        # their read → mutate → write; different uploads stay independent.
        self._upload_locks = KeyedLocks()
        self._last_session_mirror: dict[str, float] = {}
        # Holds strong references to background assembly tasks so the event loop
        # cannot garbage-collect them mid-execution (see BackgroundTaskRegistry).
        self._background_tasks = BackgroundTaskRegistry()
        self._head_prober = UploadHeadProber(media)
        # None when Google Drive import is off; every Drive route then 404s.
        self.drive = drive
        # The import task running for each (upload, file), so a second request
        # for the same file joins it rather than racing it.
        self._imports: dict[tuple[str, str], asyncio.Task[Any]] = {}
        # Held while an import is being started, before its task exists to join.
        self._import_start_locks = KeyedLocks()

    async def initiate(self, payload: InitiateUploadRequest, *, actor: Actor | None = None) -> dict[str, Any]:
        if actor is not None:
            async with self.repository.admission(actor.user_id) as active_uploads:
                limit = max(1, self.settings.max_concurrent_uploads_per_user)
                if active_uploads >= limit:
                    raise AppError(
                        f"You already have {limit} uploads in flight. Complete or abort an upload before starting another.",
                        status_code=429,
                    )
                return await self._initiate(payload, actor=actor)
        async with self.repository.database.unit_of_work():
            return await self._initiate(payload, actor=actor)

    async def _initiate(self, payload: InitiateUploadRequest, *, actor: Actor | None = None) -> dict[str, Any]:
        """Reserve a session and its job for a chunked upload.

        ``actor`` is the account making the request; the session records it as
        its creator (a snapshot, so a later rename or deletion of the account
        does not rewrite history). None only for a caller with no session,
        which the API never allows here — it is optional so the service stays
        usable from tests and scripts.
        """
        self._validate_declared_files(payload)
        corpus_snapshot = await self._resolve_corpus_snapshot(payload.corpusId)
        rubric_choice = await self._resolve_communication_rubric(payload.communicationRubricVersionId)
        session_id = str(uuid4())
        upload_id = str(uuid4())
        expires_at = self._expires_at()

        joined = sum(item.kind == UploadFileKind.VIDEO for item in payload.files) > 1
        prepared_files = []
        upload_files = []
        for position, item in enumerate(payload.files, start=1):
            file_id = str(uuid4())
            prepared = await self.storage.prepare_upload_file(
                upload_id=upload_id,
                session_id=session_id,
                file_id=file_id,
                kind=item.kind,
                original_name=item.originalName,
                mime_type=item.mimeType,
                size_bytes=item.sizeBytes,
                checksum_sha256=item.sha256,
                position=position if joined and item.kind == UploadFileKind.VIDEO else None,
            )
            prepared_files.append(prepared)
            upload_files.append(
                {
                    "fileId": prepared.file_id,
                    "kind": prepared.kind,
                    "originalName": prepared.original_name,
                    "safeName": prepared.safe_name,
                    "mimeType": prepared.mime_type,
                    "sizeBytes": prepared.size_bytes,
                    "checksumSha256": prepared.checksum_sha256,
                    "key": prepared.key,
                    "strategy": prepared.strategy,
                    "partSizeBytes": prepared.part_size_bytes,
                    # A direct upload's session URI, kept so cleanup can cancel
                    # it. Anyone holding it can write the object: never exposed.
                    "uploadUrl": prepared.upload_url,
                    "uploadedBytes": 0,
                    "parts": [],
                    "status": UploadStatus.INITIATED,
                    "createdAt": utc_now_iso(),
                }
            )

        task_type = task_type_for_workflow(payload.workflow)
        if joined:
            # Several recordings are joined into one before anything else runs.
            task_type = TaskType.STITCH_RECORDING
        job = await self.jobs.create_waiting_job(
            session_id,
            task_type,
            payload={"workflow": payload.workflow, "autoProcess": payload.autoProcess, "uploadId": upload_id},
        )
        session = {
            "id": session_id,
            "name": payload.sessionName or "",
            "createdAt": utc_now_iso(),
            # Who uploaded it, as they were at the time.
            PROVENANCE_KEY: actor.to_provenance() if actor is not None else None,
            "status": SessionStatus.WAITING_FOR_UPLOAD,
            "workflow": payload.workflow,
            # Long-workflow auto-crop method, the resolved occupancy rule and
            # region focus (None = the detector's own defaults); the same three
            # keys a re-detect writes.
            **payload.session_fields(),
            # Snapshot of the chosen transcription corpus (or None); inherited
            # by clip children so one pick covers every clip in the session.
            "corpus": corpus_snapshot,
            # The communication rubric version this session is marked against
            # (the active one unless the uploader chose another); inherited by
            # clip children like the case study.
            SESSION_KEY: rubric_choice,
            "upload": {
                "id": upload_id,
                "status": UploadStatus.INITIATED,
                "strategy": self.storage.strategy,
                "expiresAt": expires_at,
            },
            "job": self.jobs.public_job(job),
            "pipeline": {
                "startedAt": None,
                "endedAt": None,
                "runtimeSeconds": None,
                "mode": self.settings.whisperx_device,
            },
            "files": self._pending_session_files(upload_files),
            "outputs": empty_outputs(),
            "error": None,
        }
        upload = {
            "id": upload_id,
            "sessionId": session_id,
            # Same snapshot as the session's (see PROVENANCE_KEY above), stamped
            # here too so the per-chunk ownership guard on PUT /parts/{n} reads
            # it off the upload record it already loads, rather than paying a
            # second lookup (the session) on every chunk of a large transfer.
            PROVENANCE_KEY: actor.to_provenance() if actor is not None else None,
            "workflow": payload.workflow,
            "autoProcess": payload.autoProcess,
            "status": UploadStatus.INITIATED,
            "strategy": self.storage.strategy,
            "provider": self.storage.provider,
            "createdAt": utc_now_iso(),
            "expiresAt": expires_at,
            "files": upload_files,
            "jobId": job["id"],
        }
        await self.sessions.create_named(session)
        await self.repository.write(upload)
        await self.events.publish(session_id, "status", {"code": UploadStatus.UPLOADING, "message": "Upload session created."})
        return {
            "session": self.sessions.public_session(session),
            "uploadId": upload_id,
            "strategy": self.storage.strategy,
            "partSizeBytes": self.settings.upload_part_size_bytes,
            "expiresAt": expires_at,
            "fileUploads": [prepared.to_response() for prepared in prepared_files],
            "job": self.jobs.public_job(job),
        }

    async def _resolve_corpus_snapshot(self, corpus_id: str | None) -> dict[str, Any] | None:
        if not corpus_id:
            return None
        if self.corpora is None:
            raise AppError("Transcription corpora are not configured.", status_code=400)
        try:
            return await self.corpora.snapshot(corpus_id)
        except LookupError as error:
            raise AppError("Transcription corpus not found.", status_code=400) from error

    async def _resolve_communication_rubric(self, version_id: str | None) -> dict[str, Any] | None:
        if self.rubrics is None:
            return None
        try:
            return await self.rubrics.version_choice(version_id)
        except RubricVersionNotFound as error:
            raise AppError(str(error), status_code=400) from error

    async def put_part(self, upload_id: str, file_id: str | None, part_number: int, body: bytes) -> dict[str, Any]:
        """Store one part and record it on the upload.

        Held under the upload's lock for the whole read → store → write, so parts
        arriving in parallel (a browser with several chunk workers, or a retry
        overlapping the request it is retrying) each see the previous part's
        record. Without the lock the last writer's record wins and the other
        parts' bytes sit on disk unrecorded until ``complete`` rejects the whole
        upload as incomplete.
        """
        async with self._upload_locks.hold(upload_id), self.repository.locked(upload_id):
            upload = await self.repository.read(upload_id)
            self._assert_not_expired(upload)
            resolved_file_id = file_id or self._first_file_id(upload)
            part = await self.storage.put_part(upload, resolved_file_id, part_number, body)
            await self.repository.write(upload)
            await self._sync_pending_session_upload(upload, file_id=resolved_file_id)
        await self.events.publish(
            str(upload["sessionId"]),
            "status",
            {
                "code": UploadStatus.UPLOADING,
                "message": f"Uploaded part {part_number}.",
                "uploadId": upload_id,
                "fileId": resolved_file_id,
            },
        )
        return {"part": part, "upload": self.public_upload(upload)}

    # ------------------------------------------------------------------
    # Google Drive import: the server fetches one file's bytes itself
    # ------------------------------------------------------------------

    _IMPORTABLE_UPLOAD_STATES = frozenset({UploadStatus.INITIATED, UploadStatus.UPLOADING})

    def _require_drive(self) -> GoogleDriveClient:
        if self.drive is None:
            raise AppError("Google Drive import is not enabled on this server.", status_code=404)
        return self.drive

    def drive_file_problem(self, item: DriveFile) -> str | None:
        """Why this Drive file cannot be imported as a recording, or None."""
        if item.is_folder:
            return "This is a folder."
        if item.is_native_google_document:
            return "Google Docs, Sheets and Slides files have no video to import."
        if Path(item.name).suffix.lower() not in VIDEO_EXTENSIONS:
            return "Not a video file (MP4, MOV, MKV, WEBM, M4V or AVI)."
        if not item.size_bytes:
            return "Google Drive did not report a size for this file."
        if item.size_bytes > self.settings.max_video_upload_bytes:
            return f"Larger than the {self.settings.max_video_upload_mb} MB limit."
        return None

    def _describe_drive_file(self, item: DriveFile) -> dict[str, Any]:
        problem = self.drive_file_problem(item)
        return {
            "driveFileId": item.id,
            "name": item.name,
            "mimeType": item.mime_type,
            "sizeBytes": item.size_bytes,
            "sha256": item.sha256,
            "acceptable": problem is None,
            "reason": problem,
        }

    async def resolve_drive(self, reference: str, *, access_token: str | None = None) -> dict[str, Any]:
        """What a pasted Drive link names: one file, or the files of a folder,
        each with whether it can be imported."""
        drive = self._require_drive()
        try:
            parsed = parse_drive_reference(reference)
        except ValueError as error:
            raise AppError(str(error), status_code=400) from error
        item = await drive.get_file(parsed.id, access_token=access_token)
        if not item.is_folder:
            return {"folder": None, "files": [self._describe_drive_file(item)]}
        children = await drive.list_folder(item.id, access_token=access_token)
        return {
            "folder": {"id": item.id, "name": item.name},
            "files": [self._describe_drive_file(child) for child in children if not child.is_folder],
        }

    async def start_import(self, upload_id: str, file_id: str, request: DriveImportRequest) -> dict[str, Any]:
        """Check the Drive file against what the upload declared, record the
        import and start it in the background. Idempotent while it starts and
        runs: an overlapping request waits, then is answered with that import."""
        async with self._import_start_locks.hold(f"{upload_id}:{file_id}"):
            return await self._start_import_locked(upload_id, file_id, request)

    async def _start_import_locked(self, upload_id: str, file_id: str, request: DriveImportRequest) -> dict[str, Any]:
        drive = self._require_drive()
        key = (upload_id, file_id)
        upload = await self.repository.read(upload_id)
        record = find_upload_file(upload, file_id)
        self._assert_importable(upload, record)
        running = self._imports.get(key)
        if running is not None and not running.done():
            return {"upload": self.public_upload(upload)}

        item = await drive.get_file(request.driveFileId, access_token=request.accessToken)
        problem = self.drive_file_problem(item) if record.get("kind") == "video" else None
        if problem:
            raise AppError(problem, status_code=422)
        if item.size_bytes != int(record.get("sizeBytes") or 0):
            raise AppError(
                "That Google Drive file is not the one this upload was started for (its size differs).",
                status_code=409,
            )

        def record_start(current: dict[str, Any]) -> None:
            find_upload_file(current, file_id)["import"] = {
                "source": "google_drive",
                "driveFileId": item.id,
                "status": DriveImportStatus.RUNNING,
                "startedAt": utc_now_iso(),
                "error": None,
            }

        upload = await self._mutate_upload(upload_id, file_id, record_start)
        self._imports[key] = self._background_tasks.spawn(
            self._run_import(upload_id, file_id, item.id, request.accessToken, request.complete),
            name=f"drive-import:{upload_id}:{file_id}",
        )
        return {"upload": self.public_upload(upload)}

    def _assert_importable(self, upload: dict[str, Any], record: dict[str, Any]) -> None:
        self._assert_not_expired(upload)
        if upload.get("status") not in self._IMPORTABLE_UPLOAD_STATES:
            raise AppError("Upload is not accepting files.", status_code=409)
        if record.get("status") in {UploadStatus.COMMITTED, UploadStatus.ABORTED}:
            raise AppError("File upload is already finalized.", status_code=409)

    async def _mutate_upload(self, upload_id: str, file_id: str, mutate) -> dict[str, Any]:
        """Read, check, change and write the upload under its lock — the same
        lock browser parts take, so an import never overwrites a PDF part's
        ledger entry or the other way round."""
        async with self._upload_locks.hold(upload_id), self.repository.locked(upload_id):
            upload = await self.repository.read(upload_id)
            self._assert_importable(upload, find_upload_file(upload, file_id))
            mutate(upload)
            await self.repository.write(upload)
        return upload

    async def _run_import(
        self, upload_id: str, file_id: str, drive_file_id: str, access_token: str | None, complete: bool
    ) -> None:
        drive = self._require_drive()
        upload: dict[str, Any] | None = None
        try:
            upload = await self.repository.read(upload_id)
            record = find_upload_file(upload, file_id)

            async def on_progress(updated: dict[str, Any]) -> None:
                def merge(current: dict[str, Any]) -> None:
                    target = find_upload_file(current, file_id)
                    for field in ("parts", "uploadedBytes", "status"):
                        if field in updated:
                            target[field] = updated[field]
                    current["status"] = UploadStatus.UPLOADING

                merged = await self._mutate_upload(upload_id, file_id, merge)
                await self._sync_pending_session_upload(merged, file_id=file_id)

            await self.storage.ingest_file(
                upload,
                record,
                lambda offset: drive.stream(drive_file_id, access_token=access_token, offset=offset),
                on_progress,
            )
            await self._finish_import(upload_id, file_id, DriveImportStatus.SUCCEEDED, None)
            if complete:
                await self.complete(upload_id, CompleteUploadRequest())
        except Exception as error:
            message = error.message if isinstance(error, AppError) else "The import from Google Drive failed."
            if not isinstance(error, AppError):
                logger.exception("Drive import failed: upload=%s file=%s", upload_id, file_id)
            await self._finish_import(upload_id, file_id, DriveImportStatus.FAILED, message)
            await self._discard_if_abandoned(upload_id, upload)
        finally:
            self._imports.pop((upload_id, file_id), None)

    async def _finish_import(self, upload_id: str, file_id: str, status: DriveImportStatus, error: str | None) -> None:
        """Record how the import ended. Unlike progress, this lands whatever
        state the upload is in (an abort is exactly when it must say "failed")."""
        try:
            async with self._upload_locks.hold(upload_id), self.repository.locked(upload_id):
                upload = await self.repository.read(upload_id)
                entry = find_upload_file(upload, file_id).get("import")
                if not isinstance(entry, dict):
                    return
                entry["status"] = status
                entry["error"] = error
                entry["endedAt"] = utc_now_iso()
                await self.repository.write(upload)
        except Exception:
            logger.warning("Could not record the end of a Drive import: %s", upload_id, exc_info=True)

    async def _discard_if_abandoned(self, upload_id: str, started_as: dict[str, Any] | None) -> None:
        """An import stopped by an abort, or by the deletion of its session, may
        have written one more part (or, on GCS, finalised the object) after
        staging was cleared; clear it again. A deleted session took the upload
        row with it, so the copy read when the import started names the files."""
        try:
            try:
                upload = await self.repository.read(upload_id)
            except FileNotFoundError:
                if started_as is not None:
                    await self._abort_upload_objects(started_as)
                return
            if upload.get("status") in {UploadStatus.ABORTED, UploadStatus.EXPIRED}:
                await self._abort_upload_objects(upload)
        except Exception:
            logger.warning("Could not clean up after a stopped Drive import: %s", upload_id, exc_info=True)

    async def drain_imports(self) -> None:
        """Wait for every running import (tests; shutdown)."""
        while self._imports:
            await asyncio.gather(*list(self._imports.values()), return_exceptions=True)

    async def recover_interrupted_imports(self) -> None:
        """An import still ``running`` at boot was cut short by the restart:
        its task, and the user's token with it, died with the old process.
        Say so, so the browser offers the import again (it resumes from the
        parts already stored)."""
        for candidate in await self.repository.read_all():
            if not any(self._import_running(record) for record in candidate.get("files") or []):
                continue
            upload_id = str(candidate["id"])
            async with self._upload_locks.hold(upload_id), self.repository.locked(upload_id):
                upload = await self.repository.read(upload_id)
                for record in upload.get("files") or []:
                    if self._import_running(record):
                        record["import"]["status"] = DriveImportStatus.FAILED
                        record["import"]["error"] = "Interrupted by a server restart. Import it again to continue."
                        record["import"]["endedAt"] = utc_now_iso()
                await self.repository.write(upload)

    @staticmethod
    def _import_running(record: dict[str, Any]) -> bool:
        entry = record.get("import")
        return isinstance(entry, dict) and entry.get("status") == DriveImportStatus.RUNNING

    def _import_in_progress(self, upload_id: str, record: dict[str, Any]) -> bool:
        """Whether another task here is still importing this file. The record
        alone does not say so: the write of an import's end can be lost, and an
        import must not block its own completion."""
        task = self._imports.get((upload_id, str(record["fileId"])))
        return self._import_running(record) and task is not None and task is not asyncio.current_task()

    async def status(self, upload_id: str) -> dict[str, Any]:
        upload = await self.repository.read(upload_id)
        if self._is_expired(upload) and upload.get("status") in self._RECOVERABLE_UPLOAD_STATES:
            upload["status"] = UploadStatus.EXPIRED
        return {"upload": self.public_upload(upload)}

    async def complete(self, upload_id: str, payload: CompleteUploadRequest) -> dict[str, Any]:
        # Same lock as ``put_part``: a straggling part cannot land between the
        # completeness check and the flip to "assembling".
        async with self._upload_locks.hold(upload_id), self.repository.locked(upload_id):
            previous = await self.repository.read(upload_id)
            result = await self._complete_locked(upload_id, payload)
        if previous.get("status") not in {UploadStatus.ASSEMBLING, UploadStatus.COMMITTED}:
            self._background_tasks.spawn(
                self._assemble_and_dispatch(upload_id, bool(payload.autoProcess if payload.autoProcess is not None else previous.get("autoProcess"))),
                name=f"assemble-upload:{upload_id}",
            )
        return result

    async def _complete_locked(self, upload_id: str, payload: CompleteUploadRequest) -> dict[str, Any]:
        upload = await self.repository.read(upload_id)

        # Idempotency: already fully committed
        if upload.get("status") == UploadStatus.COMMITTED:
            session = await self.sessions.read(str(upload["sessionId"]))
            job = await self.jobs.repository.read(str(upload["jobId"])) if upload.get("jobId") else None
            return {
                "session": self.sessions.public_session(session),
                "upload": self.public_upload(upload),
                "job": self.jobs.public_job(job),
            }

        # Idempotency: assembly already running in background
        if upload.get("status") == UploadStatus.ASSEMBLING:
            session = await self.sessions.read(str(upload["sessionId"]))
            job = await self.jobs.repository.read(str(upload["jobId"])) if upload.get("jobId") else None
            return {
                "session": self.sessions.public_session(session),
                "upload": self.public_upload(upload),
                "job": self.jobs.public_job(job),
            }

        self._assert_not_expired(upload)
        if upload.get("status") not in {UploadStatus.INITIATED, UploadStatus.UPLOADING, UploadStatus.FAILED}:
            raise AppError("Upload cannot be completed in its current state.", status_code=409)

        if any(self._import_in_progress(upload_id, record) for record in upload.get("files") or []):
            # It would replace the object this commits, under the session's feet.
            raise AppError(
                "A file of this upload is still being imported from Google Drive. Try again when it has finished.",
                status_code=409,
            )

        # Lightweight completeness check: verify the object is actually present
        # before committing. What "present" means differs by backend — every
        # part of the plan initiate handed out, locally; the bucket object itself,
        # on GCS, which never has parts to relay — so this is delegated rather
        # than assumed here. The heavy SHA-256 + file-assembly work happens in
        # the background via complete_file.
        for file_record in upload.get("files") or []:
            await self.storage.verify_received(upload, file_record)

        should_process = upload.get("autoProcess")
        if payload.autoProcess is not None:
            should_process = payload.autoProcess

        # Mark as assembling immediately so duplicate requests are rejected and
        # the client knows the server has started work. The resolved autoProcess
        # is recorded too, so a restart can resume assembly with the same answer.
        upload["status"] = UploadStatus.ASSEMBLING
        upload["assemblingAt"] = utc_now_iso()
        upload["autoProcess"] = bool(should_process)
        await self.repository.write(upload)

        upload_ref = {
            "id": upload["id"],
            "status": UploadStatus.ASSEMBLING,
            "strategy": upload.get("strategy"),
            "assemblingAt": upload["assemblingAt"],
        }

        def to_assembling(current: dict[str, Any]) -> Any:
            current["status"] = SessionStatus.ASSEMBLING
            current["error"] = None
            current["upload"] = upload_ref
            return None

        session = await self.sessions.update(str(upload["sessionId"]), to_assembling)
        await self.events.publish(
            str(session["id"]),
            "status",
            {"code": UploadStatus.ASSEMBLING, "message": "Assembling uploaded parts into final files..."},
        )

        # Fire-and-forget: heavy I/O (part concatenation, SHA-256, ffprobe) runs in
        # a background asyncio task so this HTTP handler returns in < 1 s. The task
        # is tracked in a registry to keep a strong reference (a bare
        # asyncio.create_task can be garbage-collected mid-run) and to surface
        # any unhandled exception.
        job = await self.jobs.repository.read(str(upload["jobId"])) if upload.get("jobId") else None
        return {
            "session": self.sessions.public_session(session),
            "upload": self.public_upload(upload),
            "job": self.jobs.public_job(job),
        }

    async def _assemble_and_dispatch(self, upload_id: str, should_process: bool) -> None:
        """Background task: concatenate upload parts, validate, then start the processing job.

        Runs outside any HTTP request context so it must be self-contained and must
        handle its own exceptions — any unhandled error here would be silently swallowed
        by asyncio.create_task, so we catch broadly and emit an SSE error event instead.
        """
        session_id: str | None = None
        # Objects this run committed and still owns, by file id (a joined upload
        # has several videos). If the run fails
        # before the upload record is durable they are removed again (see
        # _discard_committed_objects), so a rejected upload leaves nothing the
        # media mount could serve or the bucket keep.
        owned_refs: dict[str, dict[str, Any]] = {}
        upload: dict[str, Any] | None = None
        try:
            upload = await self.repository.read(upload_id)
            session_id = str(upload["sessionId"])

            # The browser never used its own session for a file the server
            # imported; closed before the object is read, so nothing replaces it.
            await self.storage.cancel_transfers(
                [record for record in upload.get("files") or [] if record.get("import")]
            )

            committed_refs: dict[str, dict[str, Any]] = {}
            for file_record in upload.get("files") or []:
                storage_ref = await self.storage.complete_file(upload, file_record)
                committed_refs[str(file_record["fileId"])] = storage_ref
                owned_refs[str(file_record["fileId"])] = dict(storage_ref)

            case_study_record = self._file_by_kind(upload.get("files") or [], "caseStudy")
            video_refs = [
                committed_refs[str(record["fileId"])]
                for record in self._video_records(upload.get("files") or [])
            ]
            case_study_ref = committed_refs.get(str(case_study_record.get("fileId")))
            if not video_refs or not case_study_ref:
                raise AppError("Both video and caseStudy uploads must be completed.", status_code=400)

            # Every part is judged, not just the first: one unreadable recording
            # fails the whole upload (and discards every part this run committed).
            for video_ref in video_refs:
                await self._validate_committed_video(video_ref)
            await self._validate_committed_case_study(case_study_ref)

            public_url = self.storage.public_url_for_key(str(case_study_ref.get("key") or ""))
            uploaded_case_study_ref = case_study_ref
            (
                case_study_ref,
                case_study_asset,
                case_study_deduplicated,
            ) = await self.rubric_assets.register_case_study_storage_ref(
                storage_ref=case_study_ref,
                original_name=str(case_study_record.get("originalName") or ""),
                safe_name=str(case_study_record.get("safeName") or ""),
                public_url=public_url,
            )
            case_study_record["storageRef"] = case_study_ref
            # From here the case study is a shared rubric asset (possibly
            # another session's deduplicated object), no longer this upload's
            # to delete.
            owned_refs.pop(str(case_study_record["fileId"]), None)
            jobs = await self._commit_assembled(
                upload, should_process, video_refs, case_study_ref, case_study_asset, case_study_deduplicated,
            )

            # Staging is only released once both records are durable. This is
            # release_staging, not abort_upload: on GCS abort_upload deletes the
            # bucket object itself (it exists to discard an *abandoned* upload's
            # objects), which would delete the very files _commit_assembled just
            # made durable — see the module docstring's finding 3b.
            try:
                await self.storage.release_staging(upload)
            except OSError:
                logger.warning("Committed upload parts need cleanup: %s", upload_id, exc_info=True)
            await self.events.publish(session_id, "status", {"code": "upload_committed", "message": "Upload committed."})
            for job in jobs:
                await self.jobs.start_job(job)
            if case_study_deduplicated:
                # The session points at the shared object now, so this upload's
                # own copy is redundant, unless the shared one *is* this copy
                # (a retry that finds its own registration), which is kept.
                await self._discard_committed_objects(upload_id, [uploaded_case_study_ref])

        except Exception as error:
            # The session was deleted while this ran, and its upload row with
            # it: nothing can retry or abort this upload any more, so what this
            # run committed would stay in storage with nothing naming it.
            if await self._session_gone(session_id):
                await self._discard_orphaned_assembly(upload_id, upload, list(owned_refs.values()))
                return
            try:
                await self._assembly_failed(upload_id, session_id, error, owned_refs=list(owned_refs.values()))
            except FileNotFoundError:
                if await self._session_gone(session_id):
                    await self._discard_orphaned_assembly(upload_id, upload, list(owned_refs.values()))
                    return
                # Committed, and its record already swept: the objects are the
                # session's now, whatever failed after the commit.
                logger.warning("Post-assembly operation failed for %s", upload_id, exc_info=error)

    async def _session_gone(self, session_id: str | None) -> bool:
        """Judged by the session itself. A missing upload row does not say so:
        the expiry sweep removes that of a committed upload."""
        if session_id is None:  # the upload row was already gone, or unreadable, at the start
            return False
        try:
            await self.sessions.read(session_id)
        except FileNotFoundError:
            return True
        except Exception:
            return False
        return False

    async def _discard_orphaned_assembly(
        self, upload_id: str, upload: dict[str, Any] | None, owned_refs: list[dict[str, Any]],
    ) -> None:
        """Clean up after an assembly whose session (and so upload row) was
        deleted under it: the objects it committed, and whatever else of the
        upload is left (staging; on GCS the direct-upload objects). A case
        study already registered as a rubric asset is shared and stays."""
        logger.info("Upload %s was deleted with its session during assembly; discarding its objects.", upload_id)
        await self._discard_committed_objects(upload_id, owned_refs)
        if upload is not None:
            await self.discard_deleted_upload(upload)

    async def uncommitted_uploads(self, session_id: str) -> list[dict[str, Any]]:
        """The session's uploads that never committed. Their objects are named
        by the upload record alone (the session document has no storage ref
        yet), so a delete reads them before the row, and the record with it, goes."""
        return [
            upload for upload in await self.repository.read_for_session(session_id)
            if upload.get("status") != UploadStatus.COMMITTED
        ]

    async def discard_deleted_upload(self, upload: dict[str, Any]) -> None:
        """Remove what an upload of a deleted session left in storage. Best effort."""
        try:
            await self._abort_upload_objects(upload)
        except Exception:
            logger.warning("Could not clean up deleted upload %s; it needs manual cleanup.",
                           upload.get("id"), exc_info=True)

    async def _without_shared_objects(self, upload: dict[str, Any]) -> dict[str, Any]:
        """The upload, naming only the files that are still its own to delete.

        A case study registered as a rubric asset is shared from that moment:
        later uploads of the same PDF are deduplicated onto its object, so an
        upload that fails after the registration (and is then aborted, or
        expires) must not delete it with the rest."""
        # Judged by the file's own key, the one ``abort_upload`` deletes. A
        # deduplicated case study's ``storageRef`` names the asset's key
        # instead; that object is never this upload's, and its own redundant
        # copy at its own key is still its to discard.
        files = list(upload.get("files") or [])
        shared = await self.rubric_assets.registered_storage_keys(
            str(record.get("key") or "") for record in files
        )
        kept = [record for record in files if str(record.get("key") or "") not in shared]
        return {**upload, "files": kept}

    async def _abort_upload_objects(self, upload: dict[str, Any]) -> None:
        """Stop the transfers of an ended upload, then delete every file that is
        still its own. Never under a database lock: it waits on the provider."""
        own = await self._without_shared_objects(upload)
        await self.storage.cancel_transfers(own["files"])
        await self.storage.abort_upload(own)

    async def _commit_assembled(
        self, upload: dict[str, Any], should_process: bool,
        video_refs: list[dict[str, Any]], case_study_ref: dict[str, Any],
        case_study_asset: dict[str, Any] | None, case_study_deduplicated: bool,
    ) -> list[dict[str, Any]]:
        """Make the upload and its session durable, and queue the jobs that
        follow: for one recording, ``prepare_media`` plus the processing job
        when ``should_process`` (``queue_follow_on_jobs``); for several, the
        ``stitch_recording`` job that joins them and then queues those same
        jobs itself. The jobs are queued unstarted and returned for the caller
        to start once staging is released."""
        upload_id = str(upload["id"])
        session_id = str(upload["sessionId"])
        async with self.repository.locked(upload_id):
            current = await self.repository.read(upload_id)
            if current.get("status") != UploadStatus.ASSEMBLING:
                raise AppError("Upload is no longer assembling.", status_code=409)
            current["files"] = upload["files"]
            upload = current
            video_file_records = self._video_records(upload.get("files") or [])
            joined = len(video_refs) > 1
            case_study_file_record = self._file_by_kind(upload.get("files") or [], "caseStudy")
            if not joined:
                # A joined upload has no source video yet: the stitch job
                # produces it, and records it when it does.
                await self.videos.save(
                    session_id, video_refs[0],
                    original_name=str(video_file_records[0].get("originalName") or ""),
                    safe_name=str(video_file_records[0].get("safeName") or ""),
                )

            upload["status"] = UploadStatus.COMMITTED
            upload["committedAt"] = utc_now_iso()

            upload_ref = {
                "id": upload["id"],
                "status": UploadStatus.COMMITTED,
                "strategy": upload.get("strategy"),
                "committedAt": upload["committedAt"],
            }
            committed_parts = [
                committed_file_meta(
                    original_name=record.get("originalName"),
                    safe_name=record.get("safeName"),
                    storage_ref=ref,
                )
                for record, ref in zip(video_file_records, video_refs)
            ]
            committed_files = {
                "video": None if joined else committed_parts[0],
                "caseStudy": case_study_file_meta(
                    original_name=case_study_file_record.get("originalName"),
                    safe_name=case_study_file_record.get("safeName"),
                    storage_ref=case_study_ref,
                    rubric_asset=case_study_asset,
                    rubric_deduplicated=case_study_deduplicated,
                ),
            }

            if joined:
                committed_files["videoParts"] = committed_parts
                # The join comes first and hands the session on itself (the same
                # follow-on jobs as below, once there is one video), so it is
                # queued whether or not the upload asked to be processed:
                # ``autoProcess`` rides in its payload for that hand-off.
                stitch_job = await self.jobs.enqueue(
                    session_id,
                    TaskType.STITCH_RECORDING,
                    {"uploadId": upload_id, "workflow": upload.get("workflow"), "autoProcess": should_process},
                    auto_start=False,
                )
                to_start = [stitch_job]
                public_stitch_job = self.jobs.public_job(stitch_job)

                def hand_on(current: dict[str, Any]) -> None:
                    current["status"] = SessionStatus.QUEUED
                    current["error"] = None
                    current["job"] = public_stitch_job
            else:
                follow_on = await queue_follow_on_jobs(
                    self.jobs, session_id, upload_id=upload_id, workflow=upload.get("workflow"),
                    should_process=should_process,
                )
                to_start = follow_on.to_start

                def hand_on(current: dict[str, Any]) -> None:
                    follow_on.apply(current, committed_files["video"])

            def commit_session(current: dict[str, Any]) -> Any:
                current["upload"] = upload_ref
                current["files"] = committed_files
                hand_on(current)
                return None

            # Persist both records before touching the filesystem. If the process
            # crashes here, both records show their final state and startup
            # recovery has nothing to fix.  Any orphaned part files left by a
            # crash-before-abort are wasteful but safe and can be GC'd later.
            await self.repository.write(upload)
            await self.sessions.update(session_id, commit_session)

            # Part files are only deleted once both records are durable.
            return to_start

    async def _discard_committed_objects(self, upload_id: str, refs: list[dict[str, Any]]) -> None:
        """Remove objects an assembly committed that no session will use: a
        failed run's, or its own copy of an already registered case study.

        ``abort_upload`` only reaches staging (and, on GCS, deliberately nothing
        once committed), so without this a video that failed validation stays
        under ``/media/source`` or in the bucket forever. Best effort: a
        cleanup that cannot finish is logged and never replaces the error that
        got us here.
        """
        try:
            shared = await self.rubric_assets.registered_storage_keys(str(ref.get("key") or "") for ref in refs)
        except Exception:
            # Unknown is treated as shared: a leaked object is recoverable, a
            # deleted rubric asset is not.
            logger.warning("Could not tell which objects of upload %s are shared; keeping them.",
                           upload_id, exc_info=True)
            return
        for ref in refs:
            if str(ref.get("key") or "") in shared:
                continue
            try:
                await self.storage.delete_committed_object(ref)
            except Exception:
                logger.warning(
                    "Could not remove committed object %s of upload %s; it needs manual cleanup.",
                    ref.get("key"),
                    upload_id,
                    exc_info=True,
                )

    async def _assembly_failed(
        self,
        upload_id: str,
        session_id: str | None,
        error: Exception,
        *,
        owned_refs: list[dict[str, Any]] | None = None,
    ) -> None:
        logger.error("Upload assembly failed: %s", upload_id, exc_info=error)
        async with self.repository.locked(upload_id):
            current = await self.repository.read(upload_id)
            if current.get("status") != UploadStatus.ASSEMBLING:
                logger.warning("Post-assembly operation failed for %s", upload_id, exc_info=error)
                return
            # Only while the upload is still assembling: once the commit is
            # durable these objects belong to the session. And only when they
            # are not the sender's only copy: a relayed upload's objects are
            # rebuilt from the parts it keeps, but a direct (GCS) upload *is*
            # the object, so a failure the retry of /complete could clear must
            # keep it — it is discarded when the failure is final, or when the
            # failed upload is aborted or expires (``abort_upload``).
            if self.storage.relays_parts or not is_retryable_failure(error):
                await self._discard_committed_objects(upload_id, owned_refs or [])
            # Mark the upload itself failed — leaving it on "assembling" would
            # make every retry of /complete hit the idempotency branch and
            # return "assembling" forever, with no way to recover client-side.
            # A "failed" upload falls through the idempotency checks, so the
            # client can POST /complete again to retry assembly (part files are
            # only deleted after a successful commit).
            try:
                failed_upload = await self.repository.read(upload_id)
                failed_upload["status"] = UploadStatus.FAILED
                failed_upload["error"] = str(error)
                failed_upload["failedAt"] = utc_now_iso()
                await self.repository.write(failed_upload)
            except Exception:
                logger.exception("Failed to persist failed upload state for upload %s.", upload_id)
                raise
            if session_id:
                try:
                    await self.sessions.update(session_id, self._fail_session_mutator(str(error)))
                    await self.events.publish(
                        session_id,
                        "status",
                        {"code": UploadStatus.FAILED, "message": f"Upload assembly failed: {error}"},
                    )
                except Exception:
                    logger.exception("Failed to persist failed session state for upload %s.", upload_id)
                    raise

    async def abort(self, upload_id: str) -> dict[str, Any]:
        async with self._upload_locks.hold(upload_id), self.repository.locked(upload_id):
            upload, answer = await self._abort_locked(upload_id)
        # Outside the lock, which on SQLite is the whole database's. The upload
        # is ``aborted`` by now, so nothing commits it or adds to it, and one
        # interrupted here is finished by the expiry sweep.
        await self._abort_upload_objects(upload)
        await self._forget_closed_transfers(upload)
        return answer

    async def _forget_closed_transfers(self, upload: dict[str, Any]) -> None:
        """Drop the stored session URIs ``cancel_transfers`` closed. Best effort."""
        still_open = {record["fileId"] for record in upload.get("files") or [] if record.get("uploadUrl")}
        upload_id = str(upload["id"])
        try:
            async with self._upload_locks.hold(upload_id), self.repository.locked(upload_id):
                current = await self.repository.read(upload_id)
                spent = [record for record in current.get("files") or []
                         if record.get("uploadUrl") and record["fileId"] not in still_open]
                for record in spent:
                    del record["uploadUrl"]
                if spent:
                    await self.repository.write(current)
        except FileNotFoundError:
            pass  # the session, and the record with it, was deleted meanwhile
        except Exception:
            logger.warning("Could not drop the closed upload sessions of %s", upload_id, exc_info=True)

    async def _abort_locked(self, upload_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        upload = await self.repository.read(upload_id)
        if upload.get("status") in {UploadStatus.COMMITTED, UploadStatus.ASSEMBLING}:
            raise AppError("Committed source uploads cannot be aborted.", status_code=409)
        upload["status"] = UploadStatus.ABORTED
        upload["abortedAt"] = utc_now_iso()
        await self.repository.write(upload)

        def cancel(current: dict[str, Any]) -> Any:
            current["status"] = SessionStatus.CANCELLED
            current["error"] = "Upload aborted."
            return None

        session = await self.sessions.update(str(upload["sessionId"]), cancel)
        if upload.get("jobId"):
            await self.jobs.cancel(str(upload["jobId"]), "Upload aborted.")
        return upload, {"upload": self.public_upload(upload), "session": self.sessions.public_session(session)}

    async def recover_stale_assembling_uploads(self) -> None:
        """Resume — or, when nothing is left to resume, fail — work stuck in ``"assembling"``.

        Background assembly tasks are bound to the process lifetime: a server
        restart (including hot-reload) silently kills them, leaving the upload
        record and the session in ``"assembling"`` indefinitely.

        Pass 1 — upload records in ``"assembling"``:
            The parts are still on disk (they are only deleted after a commit),
            and ``_assemble_and_dispatch`` is idempotent by construction (temp
            file + rename, then records). So the right recovery is to run it
            again, not to make the user re-send the file. It is only failed when
            its part ledger would not pass ``complete``'s own check.

        Pass 2 — session records still in ``"assembling"`` with no upload record
        in that state:
            The narrow window where the upload record was committed but the
            session write did not complete. Failed through ``update`` so only
            the status and error move; the rest of the document is kept.
        """
        _FAILURE_MESSAGE = (
            "Upload assembly was interrupted by a server restart and its parts are incomplete. "
            "Please start a new assessment to re-upload."
        )
        resumed = 0
        failed = 0

        # --- Pass 1: upload records stuck in "assembling" -------------------
        try:
            all_uploads = await self.repository.read_all()
        except Exception as exc:  # noqa: BLE001
            logger.error("Startup upload recovery: could not read upload records — %s", exc)
            return

        stale_uploads = [u for u in all_uploads if u.get("status") == UploadStatus.ASSEMBLING]
        resumed_sessions: set[str] = set()

        for upload in stale_uploads:
            upload_id = str(upload.get("id", ""))
            session_id = str(upload.get("sessionId", ""))

            if await self._recovery_can_resume(upload):
                self._background_tasks.spawn(
                    self._assemble_and_dispatch(upload_id, bool(upload.get("autoProcess"))),
                    name=f"assemble-upload:{upload_id}",
                )
                resumed += 1
                resumed_sessions.add(session_id)
                logger.warning(
                    "Startup upload recovery: upload %s (session %s) was mid-assembly; resuming assembly.",
                    upload_id,
                    session_id,
                )
                continue

            try:
                upload["status"] = UploadStatus.FAILED
                upload["failedAt"] = utc_now_iso()
                upload["error"] = _FAILURE_MESSAGE
                await self.repository.write(upload)
            except Exception as exc:  # noqa: BLE001
                logger.error("Startup upload recovery: could not mark upload %s as failed — %s", upload_id, exc)
                continue

            if not session_id:
                continue
            try:
                await self.sessions.update(session_id, self._fail_if_assembling(_FAILURE_MESSAGE))
                failed += 1
                logger.warning(
                    "Startup upload recovery: upload %s (session %s) had incomplete parts; marked failed.",
                    upload_id,
                    session_id,
                )
            except FileNotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.error("Startup upload recovery: could not update session %s — %s", session_id, exc)

        # --- Pass 2: sessions still "assembling" with no upload to resume -----
        try:
            all_sessions = await self.sessions.list_sessions()
        except Exception as exc:  # noqa: BLE001
            logger.error("Startup upload recovery: could not read session records — %s", exc)
            return

        for entry in all_sessions:
            if entry.get("status") != UploadStatus.ASSEMBLING:
                continue
            session_id = str(entry.get("id") or "")
            if not session_id or session_id in resumed_sessions:
                continue
            try:
                # ``entry`` is a list projection, not a document: it must never be
                # written back. ``update`` re-reads the real row and patches it.
                await self.sessions.update(session_id, self._fail_if_assembling(_FAILURE_MESSAGE))
                failed += 1
                logger.warning(
                    "Startup upload recovery: orphaned assembling session %s marked failed.",
                    session_id,
                )
            except FileNotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001
                logger.error("Startup upload recovery: could not update orphaned session %s — %s", session_id, exc)

        if resumed or failed:
            logger.warning(
                "Startup upload recovery complete: %d assembly(ies) resumed, %d record(s) failed.",
                resumed,
                failed,
            )

    async def _recovery_can_resume(self, upload: dict[str, Any]) -> bool:
        """Whether ``_assemble_and_dispatch`` should be resumed for this upload:
        exactly when ``complete`` would have admitted it.

        On a backend that relays parts that is ``verify_received`` over the part
        ledger, which costs no I/O. A backend that does not (GCS: the browser
        PUT straight at the bucket, there is no ledger) has nothing local to
        check; the resumed ``complete_file`` re-reads the bucket object itself.
        """
        files = upload.get("files") or []
        if not files:
            return False
        if not self.storage.relays_parts:
            return True
        try:
            for file_record in files:
                await self.storage.verify_received(upload, file_record)
        except AppError:
            return False
        return True

    @staticmethod
    def _fail_if_assembling(message: str):
        def mutate(session: dict[str, Any]) -> Any:
            return fail_session(session, message, expected_status=SessionStatus.ASSEMBLING)

        return mutate

    @staticmethod
    def _fail_session_mutator(message: str):
        def mutate(session: dict[str, Any]) -> Any:
            return fail_session(session, message)

        return mutate

    # Pre-commit upload states whose session/job may still be safely failed by
    # the expiry sweep. A session past these (uploaded/queued/processing/…) has
    # already left the upload phase and must never be clobbered by cleanup.
    _RECOVERABLE_UPLOAD_STATES = frozenset({UploadStatus.INITIATED, UploadStatus.UPLOADING, UploadStatus.FAILED})
    # Terminal: only storage and the record are left to reclaim.
    _ENDED_UPLOAD_STATES = frozenset({UploadStatus.COMMITTED, UploadStatus.ABORTED, UploadStatus.EXPIRED})
    _RECOVERABLE_SESSION_STATES = frozenset({"waiting_for_upload", UploadStatus.UPLOADING, UploadStatus.ASSEMBLING})

    async def recover_expired_uploads(self) -> None:
        """Reclaim uploads abandoned mid-transfer once their TTL has elapsed.

        The ``assembling`` sweep (``recover_stale_assembling_uploads``) only covers
        uploads killed during background assembly. An upload interrupted *earlier*
        — during part transfer — is left in ``initiated``/``uploading`` with its
        raw part files on disk and its session pinned at ``waiting_for_upload``.
        Nothing else deletes those parts, so a 500 MB video interrupted by, say, a
        transient ``os.replace`` failure (now retried, but any client disconnect
        does the same) leaks its bytes indefinitely and leaves a dead session card.

        TTL (``expiresAt``, default 24h) is the safety signal: an upload still
        inside its window may be a live transfer, so only *expired* records are
        reclaimed. Each is first marked ``expired`` with its still-pre-commit
        session failed and its pending job cancelled; then the direct transfers of
        all of them are stopped together, within one time limit, so an unreachable
        provider cannot hold startup up once per upload; then their data and
        records are deleted. A ``committed`` upload's session/job are already past
        the upload phase and are left untouched. All steps are idempotent, so
        repeated startups and a later explicit abort cannot double-act or corrupt
        state, and a pass cut short is finished by the next one.
        """
        try:
            all_uploads = await self.repository.read_all(expired=True)
        except Exception as exc:  # noqa: BLE001
            logger.error("Expired-upload sweep: could not read upload records — %s", exc)
            return

        ended: list[dict[str, Any]] = []
        for candidate in all_uploads:
            try:
                upload = await self._expire_upload(str(candidate["id"]))
                if upload is not None:
                    ended.append(await self._without_shared_objects(upload))
            except FileNotFoundError:
                continue
            except Exception:
                logger.warning("Expired upload cleanup will be retried: %s", candidate["id"], exc_info=True)
        await self.storage.cancel_transfers([record for upload in ended for record in upload["files"]])

        reclaimed = 0
        for upload in ended:
            try:
                reclaimed += await self._reclaim_expired_upload(str(upload["id"]))
            except FileNotFoundError:
                continue
            except Exception:
                logger.warning("Expired upload cleanup will be retried: %s", upload["id"], exc_info=True)
        if reclaimed:
            logger.warning("Expired-upload sweep complete: %d abandoned upload(s) reclaimed.", reclaimed)

    async def _expire_upload(self, upload_id: str) -> dict[str, Any] | None:
        """End an upload whose TTL has passed. Returns it when its data can be
        reclaimed: from here on nothing can commit it. ``None`` when it is still
        inside its window or being assembled."""
        async with self.repository.locked(upload_id):
            upload = await self.repository.read(upload_id)
            expires = parse_iso(upload.get("expiresAt"))
            if expires is None or expires >= datetime.now(timezone.utc):
                return None
            if upload.get("status") in self._ENDED_UPLOAD_STATES:
                return upload
            if str(upload.get("status")) not in self._RECOVERABLE_UPLOAD_STATES:
                return None
            upload["status"] = UploadStatus.EXPIRED
            upload["expiredAt"] = utc_now_iso()
            await self.repository.write(upload)

            # Fail the session, but only while it is still in the upload phase.
            def expire(current: dict[str, Any]) -> Any:
                if str(current.get("status")) not in self._RECOVERABLE_SESSION_STATES:
                    return False
                current["status"] = SessionStatus.FAILED
                current["error"] = "Upload expired before completion. Please start a new assessment to re-upload."
                return None

            session_id = str(upload.get("sessionId", ""))
            try:
                await self.sessions.update(session_id, expire)
            except FileNotFoundError:
                pass
            # Cancel the pending job (no-ops if already terminal).
            if upload.get("jobId"):
                await self.jobs.cancel(str(upload["jobId"]), "Upload expired before completion.")
            logger.warning(
                "Expired-upload sweep: upload %s (session %s) expired; session failed.", upload_id, session_id
            )
            return upload

    async def _reclaim_expired_upload(self, upload_id: str) -> int:
        """Delete the data and the record of an ended, expired upload. The caller
        has already stopped its transfers."""
        upload = await self.repository.read(upload_id)
        if upload.get("status") not in self._ENDED_UPLOAD_STATES:
            return 0
        if upload.get("status") == UploadStatus.COMMITTED:
            # A committed upload's objects are the session's source files
            # now; only its staging is left to reclaim. ``abort_upload``
            # here deleted them on GCS (same keys) once the TTL passed.
            await self.storage.release_staging(upload)
        else:
            await self.storage.abort_upload(await self._without_shared_objects(upload))
        await self.repository.delete_expired(upload_id)
        self._last_session_mirror.pop(upload_id, None)
        return 1

    def public_upload(self, upload: dict[str, Any]) -> dict[str, Any]:
        files = []
        for item in upload.get("files") or []:
            files.append(
                {
                    "fileId": item.get("fileId"),
                    "kind": item.get("kind"),
                    "originalName": item.get("originalName"),
                    "mimeType": item.get("mimeType"),
                    "sizeBytes": item.get("sizeBytes"),
                    "uploadedBytes": item.get("uploadedBytes") or 0,
                    "status": item.get("status"),
                    "import": self._public_import(item.get("import")),
                    "parts": [
                        {
                            "partNumber": part.get("partNumber"),
                            "sizeBytes": part.get("sizeBytes"),
                            "sha256": part.get("sha256"),
                        }
                        for part in item.get("parts") or []
                    ],
                }
            )
        return {
            "id": upload.get("id"),
            "sessionId": upload.get("sessionId"),
            "workflow": upload.get("workflow"),
            "status": upload.get("status"),
            "strategy": upload.get("strategy"),
            "provider": upload.get("provider"),
            "createdAt": upload.get("createdAt"),
            "expiresAt": upload.get("expiresAt"),
            "committedAt": upload.get("committedAt"),
            "files": files,
            "jobId": upload.get("jobId"),
        }

    @staticmethod
    def _public_import(entry: Any) -> dict[str, Any] | None:
        if not isinstance(entry, dict):
            return None
        return {
            "source": entry.get("source"),
            "driveFileId": entry.get("driveFileId"),
            "status": entry.get("status"),
            "error": entry.get("error"),
            "startedAt": entry.get("startedAt"),
            "endedAt": entry.get("endedAt"),
        }

    async def _sync_pending_session_upload(self, upload: dict[str, Any], *, file_id: str | None = None) -> None:
        """Mirror transfer progress onto the session, at most every few seconds.

        Always mirrors when the part just stored completed its file, so the
        session never lags a finished transfer; between those points the mirror
        is rate-limited (see ``SESSION_UPLOAD_MIRROR_INTERVAL_SECONDS``).
        """
        upload_id = str(upload["id"])
        now = time.monotonic()
        file_record = self._file_by_kind_or_id(upload, file_id)
        file_done = bool(file_record) and int(file_record.get("uploadedBytes") or 0) >= int(file_record.get("sizeBytes") or 0) > 0
        last = self._last_session_mirror.get(upload_id)
        if not file_done and last is not None and now - last < SESSION_UPLOAD_MIRROR_INTERVAL_SECONDS:
            return
        self._last_session_mirror[upload_id] = now

        upload_ref = {
            "id": upload["id"],
            "status": upload.get("status"),
            "strategy": upload.get("strategy"),
            "expiresAt": upload.get("expiresAt"),
        }
        pending_files = self._pending_session_files(upload.get("files") or [])

        def mirror(current: dict[str, Any]) -> Any:
            if str(current.get("status")) not in {SessionStatus.WAITING_FOR_UPLOAD, SessionStatus.UPLOADING}:
                # The session has moved on (assembling, committed, failed by a
                # sweep); a late part must not drag it back to a transfer state.
                return False
            current["upload"] = upload_ref
            current["files"] = pending_files
            return None

        await self.sessions.update(str(upload["sessionId"]), mirror)

    @staticmethod
    def _file_by_kind_or_id(upload: dict[str, Any], file_id: str | None) -> dict[str, Any]:
        for file_record in upload.get("files") or []:
            if file_id and str(file_record.get("fileId")) == str(file_id):
                return file_record
        return {}

    def _validate_declared_files(self, payload: InitiateUploadRequest) -> None:
        for item in payload.files:
            extension = Path(item.originalName).suffix.lower()
            if item.kind == "video":
                if item.sizeBytes > self.settings.max_video_upload_bytes:
                    raise AppError(f"Video exceeds the {self.settings.max_video_upload_mb} MB limit.", status_code=413)
                if extension not in VIDEO_EXTENSIONS:
                    raise AppError("Video file must be MP4, MOV, MKV, WEBM, M4V, or AVI.", status_code=400)
                if item.mimeType and not str(item.mimeType).startswith("video/"):
                    raise AppError("Video MIME type must start with video/.", status_code=400)
            elif item.kind == "caseStudy":
                # The declaration is the only bound either backend ever applies
                # to the transfer itself: the local one holds received bytes to
                # it (storage/local.py's cumulative guard), and GCS opens a
                # resumable session of exactly this length. So an unbounded
                # declaration is an unbounded write, and capping it here — the
                # one place both backends agree on — is what bounds both.
                ensure_case_study_declaration(
                    self.settings, file_name=item.originalName, size_bytes=item.sizeBytes, mime_type=item.mimeType,
                )

    async def _validate_committed_video(self, storage_ref: dict[str, Any]) -> None:
        # ffprobe needs a path. `materialize` is a no-op existence check on the
        # local backend and a cached download on a cloud one, so this validates
        # the bytes that were actually stored either way.
        local_path = await self.storage.materialize(storage_ref)
        storage_ref["localPath"] = str(local_path)
        try:
            await self.media.get_video_duration_seconds(local_path)
        except RuntimeError as error:
            message = str(error) or "Video validation failed."
            if "was not found in PATH" in message:
                raise AppError(message, status_code=500) from error
            raise AppError(
                "Uploaded video could not be read. Confirm the file is a valid video with readable metadata.",
                status_code=400,
            ) from error

    async def _validate_committed_case_study(self, storage_ref: dict[str, Any]) -> None:
        path = await self.storage.materialize(storage_ref)
        storage_ref["localPath"] = str(path)
        if path.suffix.lower() != ".pdf":
            raise AppError("Committed caseStudy is not a PDF file.", status_code=400)
        # The declaration only vouches for a name and a MIME type; this is the
        # first point the stored bytes can be judged, and it runs before any
        # job is queued, so a non-PDF never reaches GPU transcription.
        await asyncio.to_thread(ensure_pdf_file, path)

    @staticmethod
    def _pending_session_files(upload_files: list[dict[str, Any]]) -> dict[str, Any]:
        """``session.files`` while the upload is in transfer. A joined upload has
        no single video yet: ``video`` stays empty and ``videoParts`` carries the
        parts in join order, until the stitch job produces the joined video."""
        videos = AsyncUploadService._video_records(upload_files)
        case_study = AsyncUploadService._pending_file_meta(AsyncUploadService._file_by_kind(upload_files, "caseStudy"))
        if len(videos) <= 1:
            return {"video": AsyncUploadService._pending_file_meta(videos[0] if videos else {}), "caseStudy": case_study}
        return {
            "video": None,
            "videoParts": [AsyncUploadService._pending_file_meta(record) for record in videos],
            "caseStudy": case_study,
        }

    @staticmethod
    def _pending_file_meta(file_record: dict[str, Any]) -> dict[str, Any] | None:
        if not file_record:
            return None
        return {
            "originalName": file_record.get("originalName"),
            "fileName": file_record.get("safeName"),
            "sizeBytes": file_record.get("sizeBytes"),
            "mimeType": file_record.get("mimeType"),
            "uploadStatus": file_record.get("status"),
            "uploadedBytes": file_record.get("uploadedBytes") or 0,
        }

    @staticmethod
    def _file_by_kind(files: list[dict[str, Any]], kind: str) -> dict[str, Any]:
        for file_record in files:
            if str(file_record.get("kind")) == kind:
                return file_record
        return {}

    @staticmethod
    def _video_records(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Every video record, in join order (upload order is the order given)."""
        return [record for record in files if str(record.get("kind")) == UploadFileKind.VIDEO]

    @staticmethod
    def _first_file_id(upload: dict[str, Any]) -> str:
        files = upload.get("files") or []
        if not files:
            raise AppError("Upload has no files.", status_code=404)
        return str(files[0]["fileId"])

    def _expires_at(self) -> str:
        expires = datetime.now(timezone.utc) + timedelta(hours=max(1, self.settings.upload_session_ttl_hours))
        return expires.isoformat().replace("+00:00", "Z")

    def _is_expired(self, upload: dict[str, Any]) -> bool:
        if upload.get("status") in {UploadStatus.COMMITTED, UploadStatus.ABORTED, UploadStatus.EXPIRED}:
            return False
        expires = parse_iso(upload.get("expiresAt"))
        return expires is not None and datetime.now(timezone.utc) > expires

    def _assert_not_expired(self, upload: dict[str, Any]) -> None:
        if self._is_expired(upload):
            upload["status"] = UploadStatus.EXPIRED
            raise AppError("Upload session has expired.", status_code=410)

    async def probe_upload(self, upload_id: str) -> dict[str, Any]:
        """What ffprobe makes of the video's first bytes while it is still arriving.

        Advisory and read-only: it never takes the upload's part lock, so a
        probe cannot slow a transfer down, and an answer it cannot give is
        ``pending`` / ``inconclusive`` / ``unavailable``, not an error. A
        committed upload is ``complete`` — the session's own ``files.video.media``
        is the place to look from then on.
        """
        upload = await self.repository.read(upload_id)
        if upload.get("status") in {UploadStatus.ABORTED, UploadStatus.EXPIRED}:
            raise AppError("Upload is no longer active.", status_code=409)
        self._assert_not_expired(upload)
        video = self._file_by_kind(upload.get("files") or [], UploadFileKind.VIDEO)
        if not video:
            raise AppError("Upload has no video file.", status_code=404)
        received = int(video.get("uploadedBytes") or 0)

        if upload.get("status") == UploadStatus.COMMITTED:
            return await self._committed_probe(upload, received)
        if not self.storage.relays_parts:
            return self._probe_response(ProbeVerdict(UploadProbeStatus.UNAVAILABLE), received)
        head = await self.storage.read_received_head(upload, str(video["fileId"]), HEAD_MAX_BYTES)
        if head is None:
            # Part 1 has not arrived — or the upload committed and released its
            # staging between the read above and this one.
            if (await self.repository.read(upload_id)).get("status") == UploadStatus.COMMITTED:
                return await self._committed_probe(upload, received)
            return self._probe_response(ProbeVerdict(UploadProbeStatus.PENDING), received)
        verdict = await self._head_prober.inspect(
            upload_id, str(video["fileId"]), str(video.get("originalName") or ""), head
        )
        return self._probe_response(verdict, received)

    async def _committed_probe(self, upload: dict[str, Any], received: int) -> dict[str, Any]:
        try:
            session = await self.sessions.read(str(upload["sessionId"]))
        except FileNotFoundError:
            session = {}
        media = ((session.get("files") or {}).get("video") or {}).get("media")
        return self._probe_response(ProbeVerdict(UploadProbeStatus.COMPLETE, facts_from_media(media)), received)

    @staticmethod
    def _probe_response(verdict: ProbeVerdict, received_bytes: int) -> dict[str, Any]:
        return {
            "status": verdict.status,
            "receivedBytes": received_bytes,
            "facts": verdict.facts,
            "warnings": [str(code) for code in verdict.warnings],
        }
