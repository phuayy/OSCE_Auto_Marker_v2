"""Google Cloud Storage object storage.

The deployment backend. Two properties make it steadier than relaying bytes
through the API process:

* the browser PUTs straight at a **resumable upload session URI** that this
  server created, so a 2 GB transfer no longer dies when the API restarts, and
  an interrupted transfer resumes at its last committed offset instead of
  starting over;
* the object outlives the process that received it, so a job retried on another
  worker re-reads the same source rather than finding a half-written temp file.

Nothing here ever fetches a location supplied by a caller. The client is handed
a session URI minted from a key *this server* derived from the session id, and
at completion the server re-reads the object by that same key. A request body
carrying its own ``source_url`` would be a server-side request forgery
primitive; the key round-trip gives the same workflow without one.

Because ffmpeg, WhisperX and the scoring subprocesses are path-based,
``materialize`` streams a committed object into a local cache and verifies its
SHA-256 while doing so. The cache is keyed by object key, so a retried job on a
worker that already holds the file skips the download entirely.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import shutil
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4


from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.utils import atomic_replace, sanitize_file_name
from app.domain.enums import UploadStatus
from app.storage.base import (
    IngestProgress,
    OpenSource,
    source_is_purged,
    PreparedUploadFile,
    build_object_key,
    build_replacement_object_key,
    hash_path,
    build_storage_ref,
    find_upload_file,
    mark_file_committed,
)


logger = logging.getLogger(__name__)

_HASH_CHUNK_BYTES = 8 * 1024 * 1024

# Answers to a cancel, beside any 2xx, after which the session takes no more
# bytes: cancelled (499), unknown, or no longer available.
_SESSION_CLOSED_STATUSES = frozenset({404, 410, 499})
_CANCEL_ATTEMPTS = 3
_CANCEL_TIMEOUT_SECONDS = 4
_CANCEL_RETRY_SECONDS = 0.5
# Limit on one ``cancel_transfers`` call, whatever the number of sessions: a
# person waits for an abort, and startup waits for the expiry sweep.
_CANCEL_BUDGET_SECONDS = 5


class GcsObjectStorageService:
    provider = "gcs"
    # Tells the browser to PUT the bytes at `uploadUrl` with Content-Range
    # headers rather than relaying parts through /api/uploads/{id}/parts/{n}.
    strategy = "gcs_resumable"
    # A direct upload never has relayed parts — the browser PUTs straight at
    # the bucket — so completeness is checked against the bucket object
    # itself (see ``verify_received``), not against a ``parts`` list.
    relays_parts = False

    def __init__(self, settings: Settings) -> None:
        if not settings.gcs_bucket:
            raise AppError("STORAGE_BACKEND=gcs requires GCS_BUCKET to be set.", status_code=500)
        self.settings = settings
        self._bucket: Any | None = None
        self._bucket_lock = asyncio.Lock()
        # Of its own, so cancels that hang never use up the threads every other
        # ``to_thread`` call in the process shares.
        self._cancel_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="gcs-cancel")

    # ------------------------------------------------------------------
    # Client plumbing
    # ------------------------------------------------------------------

    async def _get_bucket(self) -> Any:
        """The bucket handle, built once per process.

        The SDK is imported lazily so a local-backend deployment never needs
        google-cloud-storage installed, and constructing the client (which reads
        credentials from disk or the metadata server) happens off the event loop.
        """
        if self._bucket is not None:
            return self._bucket
        async with self._bucket_lock:
            if self._bucket is not None:
                return self._bucket
            self._bucket = await asyncio.to_thread(self._build_bucket)
            return self._bucket

    def _client(self) -> Any:
        try:
            from google.cloud import storage  # type: ignore[import-not-found]
        except Exception as error:  # pragma: no cover - depends on deployment extras
            raise AppError(
                "STORAGE_BACKEND=gcs requires the google-cloud-storage package. "
                "Install it, or set STORAGE_BACKEND=local.",
                status_code=500,
            ) from error
        if self.settings.gcs_project:
            return storage.Client(project=self.settings.gcs_project)
        return storage.Client()

    def _build_bucket(self) -> Any:
        return self._client().bucket(self.settings.gcs_bucket)

    async def _blob(self, key: str) -> Any:
        bucket = await self._get_bucket()
        return bucket.blob(self._safe_key(key))

    @staticmethod
    def _safe_key(key: str) -> str:
        """Reject anything that is not a plain forward-slash object key.

        Every key this backend uses is server-minted, so a violation means a
        stored record was tampered with or a caller reached a method it should
        not have. Failing here also stops a doctored key from escaping the cache
        directory when the object is materialised.
        """
        normalized = str(key or "").replace("\\", "/").strip("/")
        if not normalized or ".." in normalized.split("/"):
            raise AppError("Invalid object key.", status_code=400)
        return normalized

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def ensure_layout(self) -> None:
        """Confirm the bucket is reachable and create the local object cache.

        Done at startup so a missing bucket or a bad credential surfaces as a
        boot failure rather than as a failed upload an hour later.
        """
        await asyncio.to_thread(self.settings.gcs_cache_root.mkdir, parents=True, exist_ok=True)
        bucket = await self._get_bucket()
        exists = await asyncio.to_thread(bucket.exists)
        if not exists:
            raise AppError(
                f"GCS bucket '{self.settings.gcs_bucket}' is not reachable with the configured credentials.",
                status_code=500,
            )

    # ------------------------------------------------------------------
    # Upload
    # ------------------------------------------------------------------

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
        blob = await self._blob(key)
        content_type = mime_type or "application/octet-stream"
        # `origin` is what makes the browser's cross-origin PUT survive CORS.
        # Without GCS_UPLOAD_ORIGIN the session is still created, but only a
        # same-origin or non-browser client can use it.
        session_uri = await asyncio.to_thread(
            blob.create_resumable_upload_session,
            content_type=content_type,
            size=size_bytes or None,
            origin=self.settings.gcs_upload_origin or None,
        )
        return PreparedUploadFile(
            file_id=file_id,
            kind=kind,
            key=key,
            safe_name=safe_name,
            original_name=original_name,
            mime_type=content_type,
            size_bytes=size_bytes,
            checksum_sha256=checksum_sha256,
            strategy=self.strategy,
            part_size_bytes=self.settings.upload_part_size_bytes,
            upload_url=str(session_uri),
        )

    async def store_object(
        self, *, session_id: str, kind: str, safe_name: str, source_path: Path, mime_type: str
    ) -> dict[str, Any]:
        """Upload a local file as a new object and keep it as the cached copy.

        ``if_generation_match=0`` makes the write fail rather than replace an
        object already at the key (the key is fresh, so that would be a bug,
        and the old object may be shared). The file is moved into the cache
        where ``materialize`` looks for it, so the next job does not download
        what this process just sent.
        """
        key = self._safe_key(
            build_replacement_object_key(
                object_prefix=self.settings.object_prefix, session_id=session_id, kind=kind, safe_name=safe_name
            )
        )
        content_type = mime_type or "application/octet-stream"
        blob = await self._blob(key)

        def _upload() -> tuple[int, str]:
            size = source_path.stat().st_size
            digest = hash_path(source_path)
            blob.upload_from_filename(str(source_path), content_type=content_type, if_generation_match=0)
            return size, digest

        size_bytes, digest = await asyncio.to_thread(_upload)
        cached_path = self._cache_path(key)

        def _cache() -> None:
            # Copied beside the cache entry first: the cache root may be on
            # another filesystem than the staging area, and a rename cannot
            # cross one.
            cached_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = cached_path.with_name(f".{cached_path.name}.{uuid4().hex}.partial")
            try:
                shutil.copyfile(source_path, tmp_path)
                atomic_replace(tmp_path, cached_path)
            finally:
                tmp_path.unlink(missing_ok=True)
            source_path.unlink(missing_ok=True)

        await asyncio.to_thread(_cache)
        return self._storage_ref(
            key=key,
            size_bytes=size_bytes,
            mime_type=content_type,
            digest=digest,
            local_path=str(cached_path),
            generation=self._blob_generation(blob),
        )

    async def put_part(
        self, upload: dict[str, Any], file_id: str, part_number: int, body: bytes
    ) -> dict[str, Any]:
        """Not used by this backend — parts go straight to the bucket.

        Kept on the interface, and answered with a precise error, so a client
        built against the local backend fails loudly instead of appearing to
        upload into a void.
        """
        find_upload_file(upload, file_id)
        raise AppError(
            "This deployment uploads directly to Google Cloud Storage. "
            "PUT the file at the `uploadUrl` returned by /api/uploads/initiate.",
            status_code=409,
        )

    async def ingest_file(
        self,
        upload: dict[str, Any],
        file_record: dict[str, Any],
        open_source: OpenSource,
        on_progress: IngestProgress,
    ) -> None:
        """Stream the source into the object at the file's own key.

        The browser's resumable session for this key is never used; it is
        closed when the upload is assembled. The object is finalised only when
        exactly the declared bytes arrived: anything else abandons the writer
        (see ``_abandon_writer``), so no object is created and
        ``verify_received`` refuses the upload as it would an unfinished
        browser transfer. Always starts from byte 0 (an unfinalised object
        cannot be read back to resume from).
        """
        key = self._safe_key(str(file_record.get("key") or ""))
        expected = int(file_record.get("sizeBytes") or 0)
        blob = await self._blob(key)
        writer = await asyncio.to_thread(
            blob.open,
            "wb",
            content_type=file_record.get("mimeType") or "application/octet-stream",
            chunk_size=max(self.settings.upload_part_size_bytes // (256 * 1024), 1) * 256 * 1024,
        )
        written = 0
        reported = 0
        try:
            async for chunk in open_source(0):
                written += len(chunk)
                if written > expected:
                    raise AppError(
                        f"The source of the {file_record.get('kind')} is larger than its declared {expected} bytes.",
                        status_code=409,
                    )
                await asyncio.to_thread(writer.write, chunk)
                if written - reported >= self.settings.upload_part_size_bytes:
                    reported = written
                    file_record["uploadedBytes"] = written
                    file_record["status"] = UploadStatus.UPLOADING
                    await on_progress(file_record)
            if written != expected:
                raise AppError(
                    f"The source of the {file_record.get('kind')} ended early: the file was not fully received.",
                    status_code=502,
                )
            await asyncio.to_thread(writer.close)
        except BaseException:  # a cancelled import (shutdown) included
            await self._abandon_writer(writer)
            raise
        file_record["uploadedBytes"] = written
        file_record["status"] = UploadStatus.UPLOADING
        await on_progress(file_record)

    async def _abandon_writer(self, writer: Any) -> None:
        """End a ``BlobWriter`` without creating an object, and cancel its session.

        Dropping it is not enough: garbage collection closes it, and ``close``
        uploads what is left and finalises the object, truncated. Its own
        ``terminate`` does not cancel the session (it sends the DELETE to the
        URL that started it) and leaves the buffer open when that fails. A
        closed buffer is what makes ``close`` do nothing, so that comes first,
        before anything that can fail or be interrupted.
        """
        writer._buffer.close()
        if writer._upload_and_transport is None:  # nothing was sent yet
            return
        uri = writer._upload_and_transport[0].resumable_url
        problem = await self._cancel_session(uri, self._cancel_deadline())
        if problem:
            # Only this process knew the URI, so nothing can finish that upload.
            logger.info("Could not cancel the resumable session of a stopped import (%s).", problem)

    async def verify_received(self, upload: dict[str, Any], file_record: dict[str, Any]) -> None:
        """Confirm the bucket actually holds what the browser says it sent.

        Cheap on purpose: a metadata read (``get_blob``), not a download —
        the checksum verification happens later, in the background, via
        ``complete_file``. This is what makes a direct upload's ``complete``
        call answer "was it received" honestly instead of trusting a client
        that never had any relayed parts to prove it with.
        """
        key = self._safe_key(str(file_record.get("key") or ""))
        expected_size = int(file_record.get("sizeBytes") or 0)
        bucket = await self._get_bucket()
        blob = await asyncio.to_thread(bucket.get_blob, key)
        if blob is None:
            raise AppError(
                f"{file_record.get('kind')} upload was never received by object storage.",
                status_code=400,
            )
        actual_size = int(blob.size or 0)
        if expected_size and actual_size != expected_size:
            raise AppError(
                f"{file_record.get('kind')} upload is incomplete ({actual_size}/{expected_size} bytes).",
                status_code=400,
            )

    async def complete_file(self, upload: dict[str, Any], file_record: dict[str, Any]) -> dict[str, Any]:
        """Verify the client's direct upload and commit it.

        The only thing trusted from the client is "I finished". The object is
        re-read by the server-minted key, its length checked against the
        declaration made at initiate, and its SHA-256 computed from the bytes
        actually stored. A declared checksum that does not match is a hard
        failure — the same guarantee the local backend gives at assembly time.
        """
        if not file_record.get("import"):
            # The browser sent it, so its session is finished and the URI spent.
            file_record.pop("uploadUrl", None)
        if file_record.get("status") == UploadStatus.COMMITTED and file_record.get("storageRef"):
            return dict(file_record["storageRef"])

        key = self._safe_key(str(file_record["key"]))
        expected_size = int(file_record.get("sizeBytes") or 0)
        bucket = await self._get_bucket()
        blob = await asyncio.to_thread(bucket.get_blob, key)
        if blob is None:
            raise AppError(
                f"{file_record.get('kind')} upload was never received by object storage.",
                status_code=400,
            )
        actual_size = int(blob.size or 0)
        if expected_size and actual_size != expected_size:
            raise AppError(
                f"{file_record.get('kind')} upload is incomplete ({actual_size}/{expected_size} bytes).",
                status_code=400,
            )

        cached_path, digest = await self._download_to_cache(blob, key)
        expected_sha = file_record.get("checksumSha256")
        if expected_sha and str(expected_sha).lower() != digest:
            raise AppError(f"{file_record.get('kind')} checksum mismatch.", status_code=400)

        storage_ref = self._storage_ref(
            key=key,
            size_bytes=actual_size,
            mime_type=blob.content_type or file_record.get("mimeType") or "",
            digest=digest,
            local_path=str(cached_path),
            generation=self._blob_generation(blob),
        )
        mark_file_committed(file_record, storage_ref, actual_size)
        return storage_ref

    async def read_received_head(self, upload: dict[str, Any], file_id: str, max_bytes: int) -> bytes | None:
        """Always ``None``: a resumable upload's object is not readable until
        the session is finalised, so there is no head to look at mid-transfer."""
        return None

    async def abort_upload(self, upload: dict[str, Any]) -> None:
        """Delete every object this upload may have created.

        ``cancel_transfers`` goes first. A session that was never finalized
        leaves nothing behind, so missing blobs are expected and ignored; only
        committed-then-abandoned files need removing.
        """
        bucket = await self._get_bucket()
        for file_record in upload.get("files") or []:
            raw_key = str(file_record.get("key") or "")
            if not raw_key:
                continue
            try:
                key = self._safe_key(raw_key)
            except AppError:
                continue
            try:
                await asyncio.to_thread(bucket.delete_blob, key)
            except Exception:
                # Includes NotFound for a session that never completed.
                logger.debug("Nothing to delete for aborted upload object %s.", key)
            await asyncio.to_thread(self._cache_path(key).unlink, True)

    async def cancel_transfers(self, files: list[dict[str, Any]]) -> None:
        """Close the resumable sessions of these files, dropping ``uploadUrl``
        from each record whose session is closed.

        Best effort, all at once and within ``_CANCEL_BUDGET_SECONDS``: a
        session that cannot be cancelled never stops the cleanup, and its
        record keeps the URI. After an abort or a commit the expiry sweep tries
        that once more; the sweep itself then deletes the record either way.
        The URI is a bearer capability, so it is never logged.
        """
        deadline = self._cancel_deadline()

        async def cancel(file_record: dict[str, Any]) -> None:
            problem = await self._cancel_session(str(file_record["uploadUrl"]), deadline)
            if not problem:
                del file_record["uploadUrl"]
                return
            logger.warning(
                "Could not cancel the resumable upload of %s (%s); a browser still sending may still finish it, "
                "which would leave an object that needs manual cleanup.",
                file_record.get("key"),
                problem,
            )

        await asyncio.gather(*(cancel(file_record) for file_record in files if file_record.get("uploadUrl")))

    @staticmethod
    def _cancel_deadline() -> float:
        return asyncio.get_running_loop().time() + _CANCEL_BUDGET_SECONDS

    async def _cancel_session(self, uri: str, deadline: float) -> str:
        """Cancel one resumable session; "" once it is closed, else what went wrong."""
        problem = "no answer in time"
        try:
            async with asyncio.timeout_at(deadline):
                for attempt in range(1, _CANCEL_ATTEMPTS + 1):
                    try:
                        status = await asyncio.get_running_loop().run_in_executor(
                            self._cancel_pool, self._delete_session_uri, uri
                        )
                        if 200 <= status < 300 or status in _SESSION_CLOSED_STATUSES:
                            return ""
                        problem = f"status {status}"
                    except Exception as error:
                        problem = type(error).__name__
                    if attempt < _CANCEL_ATTEMPTS:
                        await asyncio.sleep(_CANCEL_RETRY_SECONDS * attempt)
        except TimeoutError:
            pass
        return problem

    @staticmethod
    def _delete_session_uri(uri: str) -> int:
        """``DELETE`` the session URI and return the status. The URI is the
        credential, so none is added. urllib rather than httpx, which logs the
        URL of every request at INFO."""
        request = urllib.request.Request(uri, method="DELETE", headers={"Content-Length": "0"})
        try:
            with urllib.request.urlopen(request, timeout=_CANCEL_TIMEOUT_SECONDS) as response:
                return int(response.status)
        except urllib.error.HTTPError as error:
            with error:
                return int(error.code)

    async def release_staging(self, upload: dict[str, Any]) -> None:
        """Nothing to release on this backend.

        A finalized resumable session leaves no staging object behind — the
        bytes the browser PUT *are* the committed object, not a part file
        this API relayed. This must stay a no-op: the equivalent local method
        deletes staging, and calling ``abort_upload`` here instead (as
        ``_assemble_and_dispatch`` used to) deletes the objects the commit
        that just ran wrote — see the module docstring's finding 3b.
        """
        return None

    async def delete_committed_object(self, storage_ref: dict[str, Any]) -> bool:
        """Delete one committed source object, generation-scoped when known.

        Only acts on a ref this backend produced (``provider == "gcs"``); a
        foreign ref returns ``False`` so the caller falls back to its own
        cleanup. A missing object is treated as success (already gone). A
        generation mismatch means the object at this key has since been
        replaced by something else — not this ref's to delete — so that is
        also treated as "ours is gone" rather than as a failure.
        """
        if str(storage_ref.get("provider") or "") != self.provider:
            return False
        raw_key = str(storage_ref.get("key") or "")
        if not raw_key:
            return False
        key = self._safe_key(raw_key)

        from google.api_core.exceptions import NotFound, PreconditionFailed  # type: ignore[import-not-found]

        bucket = await self._get_bucket()
        generation = storage_ref.get("generation")
        kwargs: dict[str, Any] = {}
        if generation:
            kwargs["if_generation_match"] = int(generation)
        try:
            await asyncio.to_thread(bucket.delete_blob, key, **kwargs)
        except NotFound:
            pass
        except PreconditionFailed:
            logger.warning(
                "delete_committed_object: object at key %s is a different generation than %s; "
                "leaving it in place (not this ref's to delete).",
                key,
                generation,
            )
        await asyncio.to_thread(self._cache_path(key).unlink, True)
        return True

    # ------------------------------------------------------------------
    # Read side
    # ------------------------------------------------------------------

    def playback_url(self, storage_ref: dict[str, Any]) -> str | None:
        key = str(storage_ref.get("key") or "")
        if str(storage_ref.get("provider") or "") != self.provider or not key:
            return None
        return self.public_url_for_key(key)

    def public_url_for_key(self, key: str) -> str:
        """A time-limited V4 signed URL the browser can read the object from.

        Signing needs a credential that can sign: a service-account key file, or
        IAM ``signBlob`` permission on the runtime service account.
        """
        normalized = self._safe_key(key)
        try:
            blob = self._client().bucket(self.settings.gcs_bucket).blob(normalized)
            return str(
                blob.generate_signed_url(
                    version="v4",
                    expiration=timedelta(seconds=max(60, self.settings.gcs_signed_url_ttl_seconds)),
                    method="GET",
                )
            )
        except AppError:
            raise
        except Exception as error:
            raise AppError(
                "Could not sign a Google Cloud Storage URL. The runtime credential must be able to "
                "sign (a service-account key, or iam.serviceAccounts.signBlob on the attached account).",
                status_code=500,
            ) from error

    async def materialize(self, storage_ref: dict[str, Any]) -> Path:
        """Local path holding the object's bytes, downloading only if needed.

        A cached copy is accepted when its length matches the committed ref. The
        ref's SHA-256 was verified against the stored bytes at commit time, and
        re-hashing gigabytes at every job start would cost more than the download
        it is meant to avoid. Anything shorter or longer than the recorded length
        — a download killed mid-flight, say — is discarded and fetched again.
        """
        key = self._safe_key(str(storage_ref.get("key") or ""))
        expected_size = int(storage_ref.get("sizeBytes") or 0)
        cached_path = self._cache_path(key)

        def _cache_is_usable() -> bool:
            return cached_path.is_file() and (
                expected_size <= 0 or cached_path.stat().st_size == expected_size
            )

        if await asyncio.to_thread(_cache_is_usable):
            return cached_path

        bucket = await self._get_bucket()
        blob = await asyncio.to_thread(bucket.get_blob, key)
        if blob is None:
            raise AppError(f"Stored object is missing from the bucket: {key}", status_code=500)
        cached_path, digest = await self._download_to_cache(blob, key)
        expected_sha = str(storage_ref.get("checksumSha256") or "").lower()
        if expected_sha and expected_sha != digest:
            await asyncio.to_thread(cached_path.unlink, True)
            raise AppError(f"Stored object failed checksum verification: {key}", status_code=500)
        return cached_path

    async def prepare_session_sources(self, session: dict[str, Any]) -> dict[str, Any]:
        """Pull this session's sources onto local disk before a job runs them.

        Called at the head of every job execution, so a job retried on a worker
        that has never seen the session fetches what it needs, while a retry on
        the same worker reuses the cache.
        """
        files = session.get("files") or {}
        for kind in ("video", "caseStudy"):
            file_meta = files.get(kind) or {}
            if source_is_purged(file_meta):
                continue
            storage_ref = file_meta.get("storageRef")
            if not isinstance(storage_ref, dict) or not storage_ref.get("key"):
                continue
            local_path = await self.materialize(storage_ref)
            file_meta["absolutePath"] = str(local_path)
            storage_ref["localPath"] = str(local_path)
        return session

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _cache_path(self, key: str) -> Path:
        return self.settings.gcs_cache_root / self._safe_key(key)

    async def _download_to_cache(self, blob: Any, key: str) -> tuple[Path, str]:
        """Stream a blob into the object cache, returning its path and SHA-256.

        Written under a temp name and moved into place, so a killed download can
        never leave a truncated file that a later run would mistake for a
        complete one.
        """
        cached_path = self._cache_path(key)
        tmp_path = cached_path.with_name(f".{cached_path.name}.{uuid4().hex}.partial")

        def _download() -> str:
            cached_path.parent.mkdir(parents=True, exist_ok=True)
            hasher = hashlib.sha256()
            try:
                with tmp_path.open("wb") as target:
                    blob.download_to_file(target)
                with tmp_path.open("rb") as source:
                    for chunk in iter(lambda: source.read(_HASH_CHUNK_BYTES), b""):
                        hasher.update(chunk)
                atomic_replace(tmp_path, cached_path)
                return hasher.hexdigest()
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

        digest = await asyncio.to_thread(_download)
        return cached_path, digest

    def _storage_ref(
        self,
        *,
        key: str,
        size_bytes: int,
        mime_type: str,
        digest: str,
        local_path: str | None,
        generation: str | None,
    ) -> dict[str, Any]:
        return build_storage_ref(
            provider=self.provider,
            bucket=self.settings.gcs_bucket,
            key=key,
            uri=f"gs://{self.settings.gcs_bucket}/{key}",
            local_path=local_path,
            size_bytes=size_bytes,
            mime_type=mime_type,
            digest=digest,
            generation=generation,
        )

    @staticmethod
    def _blob_generation(blob: Any) -> str | None:
        generation = getattr(blob, "generation", None)
        return str(generation) if generation is not None else None


__all__ = ["GcsObjectStorageService"]
