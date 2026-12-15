"""Swap a session's case study (the content-marking rubric PDF) before it is marked.

The recording is already stored and, for a long one, already split; only the
rubric the marks will be made against was wrong. Replacing it here saves
uploading the video again.

The new PDF is stored as a *new* object, never over the old one: the old case
study may be a deduplicated rubric asset other sessions point at. Eligibility
is :func:`ensure_case_study_replaceable`, asked first so a refusal costs
nothing, and again inside the session write so the answer is about the row as
it is when the file lands, not as it was when the request began.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import UploadFile

from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.utils import sanitize_file_name, utc_now_iso
from app.domain.case_study import case_study_file_meta, ensure_case_study_replaceable
from app.services.artifact_service import case_study_too_large, ensure_case_study_declaration, ensure_pdf_file
from app.services.job_queue_service import JobQueueService
from app.services.rubric_asset_service import RubricAssetService
from app.services.session_service import SessionService
from app.storage import ObjectStorage

logger = logging.getLogger(__name__)

_COPY_CHUNK_BYTES = 1024 * 1024


class CaseStudyService:
    def __init__(
        self,
        settings: Settings,
        sessions: SessionService,
        jobs: JobQueueService,
        storage: ObjectStorage,
        rubric_assets: RubricAssetService,
    ) -> None:
        self.settings = settings
        self.sessions = sessions
        self.jobs = jobs
        self.storage = storage
        self.rubric_assets = rubric_assets

    async def replace(self, session_id: str, upload_file: UploadFile) -> dict[str, Any]:
        """Make ``upload_file`` the session's case study; returns the updated session."""
        ensure_case_study_replaceable(await self.sessions.read(session_id))
        await self.jobs.ensure_session_unoccupied(session_id)

        original_name = str(upload_file.filename or "")
        mime_type = str(upload_file.content_type or "") or None
        # Where the staging area is, an interrupted copy is swept with the rest of it.
        staging_dir = self.settings.object_storage_staging_root / "case-study-swaps"
        temp_path = staging_dir / f"{uuid4().hex}.pdf"
        try:
            size_bytes = await self._receive(upload_file, temp_path)
            ensure_case_study_declaration(
                self.settings, file_name=original_name, size_bytes=size_bytes, mime_type=mime_type
            )
            await asyncio.to_thread(ensure_pdf_file, temp_path)

            safe_name = sanitize_file_name(original_name)
            stored_ref = await self.storage.store_object(
                session_id=session_id,
                kind="caseStudy",
                safe_name=safe_name,
                source_path=temp_path,
                mime_type="application/pdf",
            )
            meta = await self._register(stored_ref, original_name, safe_name)
        finally:
            await asyncio.to_thread(temp_path.unlink, True)

        def swap(current: dict[str, Any]) -> Any:
            ensure_case_study_replaceable(current)
            current.setdefault("files", {})["caseStudy"] = {**meta, "replacedAt": utc_now_iso()}
            return None

        return await self.sessions.update(session_id, swap)

    async def _receive(self, upload_file: UploadFile, target: Path) -> int:
        """Stream the form part to ``target``, refusing as soon as it passes the cap."""
        await asyncio.to_thread(target.parent.mkdir, parents=True, exist_ok=True)
        received = 0
        with target.open("wb") as handle:
            while chunk := await upload_file.read(_COPY_CHUNK_BYTES):
                received += len(chunk)
                if received > self.settings.max_pdf_upload_bytes:
                    raise case_study_too_large(self.settings)
                await asyncio.to_thread(handle.write, chunk)
        return received

    async def _register(self, stored_ref: dict[str, Any], original_name: str, safe_name: str) -> dict[str, Any]:
        """Record the stored object as a rubric asset and build ``files.caseStudy`` from it.

        The same PDF may already be an asset (another session's upload): then
        the session points at that asset's object and the copy just stored is
        redundant, so it is deleted. A new asset keeps its object even if the
        session write that follows fails — the asset row names it, and a later
        upload of the same PDF would be deduplicated onto it.
        """
        canonical_ref, asset, deduplicated = await self.rubric_assets.register_case_study_storage_ref(
            storage_ref=stored_ref,
            original_name=original_name,
            safe_name=safe_name,
            public_url=self.storage.public_url_for_key(str(stored_ref["key"])),
        )
        if deduplicated:
            try:
                await self.storage.delete_committed_object(stored_ref)
            except Exception:  # best effort: an orphan is wasted space, not a wrong answer
                logger.warning("Could not delete the redundant case study object %s.", stored_ref["key"], exc_info=True)
        return case_study_file_meta(
            original_name=original_name,
            safe_name=safe_name,
            storage_ref=canonical_ref,
            rubric_asset=asset,
            rubric_deduplicated=deduplicated,
        )


__all__ = ["CaseStudyService"]
