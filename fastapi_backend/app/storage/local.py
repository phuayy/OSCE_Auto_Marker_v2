"""Local-disk object storage.

The development and single-box deployment backend: parts are relayed through
this API, assembled under ``OBJECT_STORAGE_ROOT`` and served from ``/media``.
Objects already sit on the worker's filesystem, so ``materialize`` is an
existence check rather than a download.
"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4


from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.utils import atomic_replace, sanitize_file_name, utc_now_iso
from app.domain.enums import UploadStatus
from app.storage.base import (
    IngestProgress,
    OpenSource,
    source_is_purged,
    PreparedUploadFile,
    build_object_key,
    build_replacement_object_key,
    build_storage_ref,
    find_upload_file,
    hash_path,
    mark_file_committed,
)


@dataclass(frozen=True)
class PartPlan:
    """Where every relayed part of one file belongs.

    ``initiate`` hands the browser ``partSizeBytes``; part N is bytes
    ``[(N-1) * part_size, N * part_size)`` of the declared file, the last one
    shorter. Assembly concatenates parts in number order, so a ledger assembles
    into the declared file only when it is exactly this plan.
    """

    size_bytes: int
    part_size_bytes: int

    @classmethod
    def of(cls, file_record: dict[str, Any], default_part_size: int) -> "PartPlan":
        part_size = int(file_record.get("partSizeBytes") or 0) or default_part_size
        return cls(size_bytes=int(file_record.get("sizeBytes") or 0), part_size_bytes=part_size)

    @property
    def part_count(self) -> int:
        return -(-self.size_bytes // self.part_size_bytes)

    def length_of(self, part_number: int) -> int | None:
        if not 1 <= part_number <= self.part_count:
            return None
        return min(self.part_size_bytes, self.size_bytes - (part_number - 1) * self.part_size_bytes)

    def unfilled(self, parts: list[dict[str, Any]]) -> list[int]:
        """Planned part numbers the ledger does not hold at their planned length."""
        recorded = {int(part.get("partNumber") or 0): int(part.get("sizeBytes") or 0) for part in parts}
        return [n for n in range(1, self.part_count + 1) if recorded.get(n) != self.length_of(n)]


class LocalObjectStorageService:
    provider = "local"
    strategy = "local_multipart"
    relays_parts = True

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def prepare_session_sources(self, session: dict[str, Any]) -> dict[str, Any]:
        """Point the session's sources at on-disk paths. Nothing to fetch: the
        objects were written to this filesystem when the upload committed."""
        files = session.get("files") or {}
        for kind in ("video", "caseStudy"):
            file_meta = files.get(kind) or {}
            if source_is_purged(file_meta):
                continue
            local_path = (file_meta.get("storageRef") or {}).get("localPath")
            if local_path:
                file_meta["absolutePath"] = str(local_path)
        return session

    async def materialize(self, storage_ref: dict[str, Any]) -> Path:
        """Local path for a committed object.

        Raises rather than returning a missing path so a caller never hands a
        phantom filename to ffmpeg and reads the failure as a codec error.
        """
        local_path = str(storage_ref.get("localPath") or "")
        if not local_path:
            raise AppError("Committed object has no local path.", status_code=500)
        path = Path(local_path)
        if not await asyncio.to_thread(path.is_file):
            raise AppError(f"Stored object is missing from local storage: {path}", status_code=500)
        return path

    async def ensure_layout(self) -> None:
        await asyncio.to_thread(self.settings.object_storage_root.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(self.settings.object_storage_staging_root.mkdir, parents=True, exist_ok=True)

    async def prepare_upload_file(
        self,
        *,
        upload_id: str,
        session_id: str,
        file_id: str,
        kind: str,
        original_name: str,
        mime_type: str,
        size_bytes: int,
        checksum_sha256: str | None,
        position: int | None = None,
    ) -> PreparedUploadFile:
        safe_name = sanitize_file_name(original_name)
        key = build_object_key(
            object_prefix=self.settings.object_prefix,
            session_id=session_id,
            kind=kind,
            safe_name=safe_name,
            position=position,
        )
        return PreparedUploadFile(
            file_id=file_id,
            kind=kind,
            key=key,
            safe_name=safe_name,
            original_name=original_name,
            mime_type=mime_type,
            size_bytes=size_bytes,
            checksum_sha256=checksum_sha256,
            strategy=self.strategy,
            part_size_bytes=self.settings.upload_part_size_bytes,
            part_url_template=f"/api/uploads/{upload_id}/parts/{{partNumber}}?fileId={file_id}",
        )

    async def put_part(self, upload: dict[str, Any], file_id: str, part_number: int, body: bytes) -> dict[str, Any]:
        if part_number < 1:
            raise AppError("partNumber must be greater than zero.", status_code=400)
        if upload.get("status") not in {UploadStatus.INITIATED, UploadStatus.UPLOADING}:
            raise AppError("Upload is not accepting parts.", status_code=409)
        file_record = find_upload_file(upload, file_id)
        if file_record.get("status") in {UploadStatus.COMMITTED, UploadStatus.ABORTED}:
            raise AppError("File upload is already finalized.", status_code=409)
        if len(body) > self.settings.upload_part_size_bytes:
            raise AppError("Uploaded part exceeds configured part size.", status_code=413)

        # Holding every part to its slot in the plan also bounds the disk: the
        # ledger can never hold more than the declared size, however many part
        # numbers a client tries.
        plan = PartPlan.of(file_record, self.settings.upload_part_size_bytes)
        expected_length = plan.length_of(part_number)
        if expected_length is None:
            raise AppError(
                f"Part {part_number} is beyond the declared size of {plan.size_bytes} bytes "
                f"({plan.part_count} parts of {plan.part_size_bytes} bytes).",
                status_code=413,
            )
        if len(body) != expected_length:
            raise AppError(
                f"Part {part_number} of the {file_record.get('kind')} must be {expected_length} bytes "
                f"({len(body)} received).",
                status_code=400,
            )

        part_path = self._part_path(str(upload["id"]), file_id, part_number)
        part_path.parent.mkdir(parents=True, exist_ok=True)

        def _write() -> str:
            digest = hashlib.sha256(body).hexdigest()
            tmp_path = part_path.with_name(f".tmp-{uuid4().hex[:8]}")
            try:
                tmp_path.write_bytes(body)
                atomic_replace(tmp_path, part_path)
            finally:
                tmp_path.unlink(missing_ok=True)
            return digest

        digest = await asyncio.to_thread(_write)
        parts = [part for part in file_record.get("parts", []) if int(part.get("partNumber") or 0) != part_number]
        parts.append(
            {
                "partNumber": part_number,
                "sizeBytes": len(body),
                "sha256": digest,
                "createdAt": utc_now_iso(),
            }
        )
        parts.sort(key=lambda item: int(item.get("partNumber") or 0))
        file_record["parts"] = parts
        file_record["uploadedBytes"] = sum(int(part.get("sizeBytes") or 0) for part in parts)
        file_record["status"] = UploadStatus.UPLOADING
        upload["status"] = UploadStatus.UPLOADING
        return {
            "fileId": file_id,
            "partNumber": part_number,
            "sizeBytes": len(body),
            "sha256": digest,
            "uploadedBytes": file_record["uploadedBytes"],
        }

    async def ingest_file(
        self,
        upload: dict[str, Any],
        file_record: dict[str, Any],
        open_source: OpenSource,
        on_progress: IngestProgress,
    ) -> None:
        """Slice the source into the file's own part plan and store each part
        through ``put_part``, so the ledger is the one a browser would leave.
        Resumes after the run of parts already recorded from part 1; any part
        past a gap is rewritten."""
        plan = PartPlan.of(file_record, self.settings.upload_part_size_bytes)
        recorded = {int(part.get("partNumber") or 0) for part in file_record.get("parts") or []}
        next_part = 1
        while next_part in recorded and next_part <= plan.part_count:
            next_part += 1
        if next_part > plan.part_count:
            return
        working = {**upload, "files": [file_record]}
        file_id = str(file_record["fileId"])
        too_large = AppError(
            f"The source of the {file_record.get('kind')} is larger than its declared {plan.size_bytes} bytes.",
            status_code=409,
        )

        async def store(body: bytes) -> None:
            nonlocal next_part
            await self.put_part(working, file_id, next_part, body)
            await on_progress(file_record)
            next_part += 1

        # The last part is held back until the source ends, so a source longer
        # than declared never leaves a ledger that looks complete.
        buffer = bytearray()
        async for chunk in open_source((next_part - 1) * plan.part_size_bytes):
            buffer.extend(chunk)
            while next_part < plan.part_count and len(buffer) >= plan.part_size_bytes:
                body = bytes(buffer[: plan.part_size_bytes])
                del buffer[: plan.part_size_bytes]
                await store(body)
            if next_part == plan.part_count and len(buffer) > (plan.length_of(next_part) or 0):
                raise too_large
        if next_part == plan.part_count and len(buffer) == plan.length_of(next_part):
            await store(bytes(buffer))
            return
        raise AppError(
            f"The source of the {file_record.get('kind')} ended early: the file was not fully received.",
            status_code=502,
        )

    async def complete_file(self, upload: dict[str, Any], file_record: dict[str, Any]) -> dict[str, Any]:
        if file_record.get("status") == UploadStatus.COMMITTED and file_record.get("storageRef"):
            return dict(file_record["storageRef"])

        expected_size = int(file_record.get("sizeBytes") or 0)
        final_path = self.settings.object_storage_root / str(file_record["key"])
        existing_ref = await asyncio.to_thread(
            self._existing_final_storage_ref,
            file_record=file_record,
            final_path=final_path,
            expected_size=expected_size,
        )
        if existing_ref is not None:
            mark_file_committed(file_record, existing_ref, expected_size)
            return existing_ref

        self._require_planned_parts(file_record)
        parts = sorted(file_record.get("parts") or [], key=lambda item: int(item.get("partNumber") or 0))

        final_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = final_path.with_name(f".{final_path.name}.{uuid4().hex}.assembling")

        def _assemble() -> str:
            hasher = hashlib.sha256()
            try:
                with tmp_path.open("wb") as target:
                    for part in parts:
                        part_path = self._part_path(
                            str(upload["id"]),
                            str(file_record["fileId"]),
                            int(part["partNumber"]),
                        )
                        if not part_path.exists():
                            raise FileNotFoundError(f"Missing upload part {part['partNumber']}.")
                        with part_path.open("rb") as source:
                            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                                hasher.update(chunk)
                                target.write(chunk)
                digest = hasher.hexdigest()
                expected_sha = file_record.get("checksumSha256")
                if expected_sha and str(expected_sha).lower() != digest:
                    raise AppError(f"{file_record.get('kind')} checksum mismatch.", status_code=400)
                atomic_replace(tmp_path, final_path)
                return digest
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

        try:
            digest = await asyncio.to_thread(_assemble)
        except FileNotFoundError:
            existing_ref = await asyncio.to_thread(
                self._existing_final_storage_ref,
                file_record=file_record,
                final_path=final_path,
                expected_size=expected_size,
            )
            if existing_ref is None:
                raise
            mark_file_committed(file_record, existing_ref, expected_size)
            return existing_ref

        storage_ref = self._storage_ref(
            key=str(file_record["key"]),
            path=final_path,
            size_bytes=expected_size,
            mime_type=file_record.get("mimeType") or "",
            digest=digest,
        )
        mark_file_committed(file_record, storage_ref, expected_size)
        return storage_ref

    async def verify_received(self, upload: dict[str, Any], file_record: dict[str, Any]) -> None:
        self._require_planned_parts(file_record)

    async def store_object(
        self, *, session_id: str, kind: str, safe_name: str, source_path: Path, mime_type: str
    ) -> dict[str, Any]:
        key = build_replacement_object_key(
            object_prefix=self.settings.object_prefix, session_id=session_id, kind=kind, safe_name=safe_name
        )
        final_path = self._resolve_key_path(key)

        def _move() -> tuple[int, str]:
            final_path.parent.mkdir(parents=True, exist_ok=True)
            size = source_path.stat().st_size
            digest = hash_path(source_path)
            # Copied beside the target first: the staging area may be another
            # filesystem, and a rename cannot cross one.
            tmp_path = final_path.with_name(f".{final_path.name}.{uuid4().hex}.partial")
            try:
                shutil.copyfile(source_path, tmp_path)
                atomic_replace(tmp_path, final_path)
            finally:
                tmp_path.unlink(missing_ok=True)
            source_path.unlink(missing_ok=True)
            return size, digest

        size_bytes, digest = await asyncio.to_thread(_move)
        return self._storage_ref(
            key=key, path=final_path, size_bytes=size_bytes, mime_type=mime_type, digest=digest
        )

    def _require_planned_parts(self, file_record: dict[str, Any]) -> None:
        """The ledger is exactly the plan: every part present at its planned
        length and nothing beyond it. A byte total is not enough — parts at the
        wrong positions can add up to the declared size around a hole."""
        plan = PartPlan.of(file_record, self.settings.upload_part_size_bytes)
        parts = file_record.get("parts") or []
        unfilled = plan.unfilled(parts)
        if unfilled:
            shown = ", ".join(str(n) for n in unfilled[:5]) + (", ..." if len(unfilled) > 5 else "")
            raise AppError(
                f"{file_record.get('kind')} upload is incomplete: {len(unfilled)} of "
                f"{plan.part_count} parts missing ({shown}).",
                status_code=400,
            )
        if len(parts) != plan.part_count:
            raise AppError(
                f"{file_record.get('kind')} upload has parts beyond its declared size.",
                status_code=400,
            )

    async def read_received_head(self, upload: dict[str, Any], file_id: str, max_bytes: int) -> bytes | None:
        """Parts 1..n as one buffer, up to ``max_bytes``, stopping at the first
        part the ledger does not list. The ledger, not the directory listing, is
        the authority: a part file is on disk a moment before it is recorded, and
        a part whose file has vanished (the upload committed and released its
        staging meanwhile) ends the head like any other gap."""
        if max_bytes <= 0:
            return None
        recorded = {int(part.get("partNumber") or 0) for part in find_upload_file(upload, file_id).get("parts") or []}
        upload_id = str(upload["id"])

        def _read() -> bytes:
            chunks: list[bytes] = []
            remaining = max_bytes
            part_number = 1
            while remaining > 0 and part_number in recorded:
                try:
                    with self._part_path(upload_id, file_id, part_number).open("rb") as source:
                        chunk = source.read(remaining)
                except FileNotFoundError:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
                part_number += 1
            return b"".join(chunks)

        return await asyncio.to_thread(_read) or None

    async def cancel_transfers(self, files: list[dict[str, Any]]) -> None:
        """Nothing to stop: ``put_part`` refuses a part of an ended upload."""

    async def abort_upload(self, upload: dict[str, Any]) -> None:
        upload_dir = self.settings.object_storage_staging_root / str(upload["id"])
        await asyncio.to_thread(lambda: shutil.rmtree(upload_dir, ignore_errors=True))

    async def release_staging(self, upload: dict[str, Any]) -> None:
        """After a successful commit, the relayed part files are pure staging —
        the final file was already assembled and renamed into place, so this is
        the same directory cleanup ``abort_upload`` does, just under a name that
        does not imply the upload itself was abandoned."""
        await self.abort_upload(upload)

    async def delete_committed_object(self, storage_ref: dict[str, Any]) -> bool:
        """Delete one committed object's file from ``object_storage_root``.

        Only acts on a ref this backend produced (``provider == "local"``); a
        foreign ref returns ``False`` so the caller can fall back to unlinking
        whatever local path it already knows about.
        """
        if str(storage_ref.get("provider") or "") != self.provider:
            return False
        key = str(storage_ref.get("key") or "")
        if not key:
            return False
        path = self._resolve_key_path(key)

        def _unlink() -> bool:
            path.unlink(missing_ok=True)
            return True

        return await asyncio.to_thread(_unlink)

    def _resolve_key_path(self, key: str) -> Path:
        """Resolve a stored key to a path under ``object_storage_root``, refusing
        anything that would escape it — the same discipline the GCS backend's
        ``_safe_key`` applies to its cache, since a doctored key here is just as
        capable of pointing outside the storage root."""
        normalized = key.replace("\\", "/").strip("/")
        if not normalized or ".." in normalized.split("/"):
            raise AppError("Invalid object key.", status_code=400)
        return self.settings.object_storage_root / normalized

    def playback_url(self, storage_ref: dict[str, Any]) -> str | None:
        key = str(storage_ref.get("key") or "")
        if str(storage_ref.get("provider") or "") != self.provider or not key:
            return None
        return self.public_url_for_key(key)

    def public_url_for_key(self, key: str) -> str:
        normalized_key = key.replace("\\", "/")
        return f"/media/source/{normalized_key}"

    def _storage_ref(
        self,
        *,
        key: str,
        path: Path,
        size_bytes: int,
        mime_type: str,
        digest: str,
    ) -> dict[str, Any]:
        return build_storage_ref(
            provider=self.provider,
            bucket=None,
            key=key,
            uri=f"file://{path}",
            local_path=str(path),
            size_bytes=size_bytes,
            mime_type=mime_type,
            digest=digest,
        )

    def _existing_final_storage_ref(
        self,
        *,
        file_record: dict[str, Any],
        final_path: Path,
        expected_size: int,
    ) -> dict[str, Any] | None:
        if not final_path.exists() or not final_path.is_file():
            return None
        actual_size = final_path.stat().st_size
        if actual_size != expected_size:
            return None

        digest = hash_path(final_path)
        expected_sha = file_record.get("checksumSha256")
        if expected_sha and str(expected_sha).lower() != digest:
            return None
        return self._storage_ref(
            key=str(file_record["key"]),
            path=final_path,
            size_bytes=expected_size,
            mime_type=file_record.get("mimeType") or "",
            digest=digest,
        )

    def _part_path(self, upload_id: str, file_id: str, part_number: int) -> Path:
        # Deliberately not under object_storage_root: that whole tree is
        # served verbatim by the /media/source mount, and an in-progress
        # upload's parts are not something a valid stream ticket should be
        # able to fetch — see Settings.object_storage_staging_root.
        return self.settings.object_storage_staging_root / upload_id / file_id / f"part-{part_number:06d}"
