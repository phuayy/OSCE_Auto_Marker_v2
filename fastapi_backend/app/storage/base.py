"""Object-storage contract shared by every backend.

The application never touches a provider SDK directly: it holds an
``ObjectStorage`` and works in terms of *storage refs* — small dictionaries that
name an object by ``provider``/``bucket``/``key`` plus its verified size and
SHA-256. A ref is always minted by the server. Nothing downstream ever accepts a
caller-supplied URL or path and fetches it, which is what keeps the "hand the
backend a source location" flow free of server-side request forgery.

Two methods carry the local/remote split:

``prepare_upload_file`` describes how the browser should send bytes — through
this API for the local backend, straight at the bucket for a cloud one — and
``materialize`` guarantees a local path for a committed object, because ffmpeg,
WhisperX and the scoring subprocesses are all path-based and cannot read a
bucket.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import uuid4


from app.core.exceptions import AppError
from app.core.utils import utc_now_iso
from app.domain.enums import UploadStatus


# The two source files a session is built from. Every object key is scoped by
# one of them, so the type belongs on the key builder and on the plan the
# browser is handed — not only in this module's __all__.
SourceFileKind = Literal["video", "caseStudy"]


@dataclass(frozen=True)
class PreparedUploadFile:
    """The upload plan for one file, returned to the browser at initiate time.

    ``strategy`` tells the client which transport to use. ``part_url_template``
    is set when parts flow through this API; ``upload_url`` is set when the
    client uploads straight to the provider. Exactly one of them is populated.
    """

    file_id: str
    kind: SourceFileKind
    key: str
    safe_name: str
    original_name: str
    mime_type: str
    size_bytes: int
    checksum_sha256: str | None
    strategy: str
    part_size_bytes: int
    part_url_template: str | None = None
    upload_url: str | None = None

    def to_response(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "fileId": self.file_id,
            "kind": self.kind,
            "key": self.key,
            "strategy": self.strategy,
            "partSizeBytes": self.part_size_bytes,
            "sizeBytes": self.size_bytes,
            "mimeType": self.mime_type,
            "originalName": self.original_name,
        }
        if self.part_url_template:
            payload["partUrlTemplate"] = self.part_url_template
        if self.upload_url:
            payload["uploadUrl"] = self.upload_url
        return payload


# Opens the bytes of a file from a byte offset on: how a server-side fetch (a
# Google Drive import) hands a backend the file it is filling.
OpenSource = Callable[[int], AsyncIterator[bytes]]
# Called after each durable step of a server-side fill with the file record as
# it now stands, so the caller can persist the ledger and report progress (or
# raise to stop the fill: the upload was aborted meanwhile).
IngestProgress = Callable[[dict[str, Any]], Awaitable[None]]


@runtime_checkable
class ObjectStorage(Protocol):
    """What the upload, job and pipeline layers require of a storage backend."""

    provider: str
    strategy: str
    # Whether bytes are relayed through this API's ``put_part`` (local) or land
    # in the bucket directly from the browser (gcs). ``AsyncUploadService``
    # reads this rather than hard-coding "does `parts` mean anything here" —
    # a GCS upload never has parts, so a completeness check keyed on them
    # would refuse every direct upload before ``verify_received`` ever ran.
    relays_parts: bool

    async def ensure_layout(self) -> None:
        """Create whatever the backend needs before the first upload."""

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
        """Mint the server-side key and the transport plan for one file.

        ``position`` is the file's place among a joined upload's recordings, and
        goes into its key; None for an upload with one video.
        """

    async def put_part(
        self, upload: dict[str, Any], file_id: str, part_number: int, body: bytes
    ) -> dict[str, Any]:
        """Accept one chunk relayed through this API."""

    async def ingest_file(
        self,
        upload: dict[str, Any],
        file_record: dict[str, Any],
        open_source: OpenSource,
        on_progress: IngestProgress,
    ) -> None:
        """Fill one upload file with bytes this server fetched itself.

        The same end state a browser transfer reaches, so ``verify_received``
        and ``complete_file`` judge it exactly as they would. The backend picks
        where to start (``open_source(offset)``): one that relays parts resumes
        after the parts it already holds. Must refuse a source longer or
        shorter than the file's declared size.
        """

    async def verify_received(self, upload: dict[str, Any], file_record: dict[str, Any]) -> None:
        """The lightweight pre-commit check ``complete`` runs under the upload lock.

        Cheap on purpose — the heavy checksum/assembly work happens in the
        background via ``complete_file``. Raises ``AppError`` (400) naming what
        is missing or short; returns normally when the backend is satisfied the
        object is fully present.
        """

    async def complete_file(self, upload: dict[str, Any], file_record: dict[str, Any]) -> dict[str, Any]:
        """Finalize one file and return its committed storage ref.

        Must verify the object actually holds the declared byte count and, when
        the client declared one, the declared SHA-256.
        """

    async def read_received_head(self, upload: dict[str, Any], file_id: str, max_bytes: int) -> bytes | None:
        """The first bytes of a file that is still arriving, for an early look.

        Read-only and bounded by ``max_bytes``. Only a *contiguous* prefix is
        meaningful, so a backend that relays parts returns the run of parts
        starting at part 1 and stops at the first gap. ``None`` when there is
        no head to read: part 1 has not arrived, or the backend cannot read an
        object that is still being written.
        """

    async def abort_upload(self, upload: dict[str, Any]) -> None:
        """Discard partial data for an abandoned (never committed) upload."""

    async def cancel_transfers(self, files: list[dict[str, Any]]) -> None:
        """Stop direct transfers of these upload files from finishing any more.

        Called before ``abort_upload``, so that nothing arrives after the
        delete, and never under a database lock: it waits on the provider.
        Bounded and best effort. ``uploadUrl`` is dropped from the records whose
        transfer is known to be closed. Nothing to do on a backend that relays
        parts, which refuses them itself.
        """

    async def release_staging(self, upload: dict[str, Any]) -> None:
        """Clean up transport-only staging after a SUCCESSFUL commit.

        Distinct from ``abort_upload``: this runs after the objects this
        upload created are already durable, so it must never delete them —
        only whatever the transport used to get the bytes there (relayed part
        files, locally; nothing, on a backend that received the bytes directly).
        """

    async def store_object(
        self, *, session_id: str, kind: SourceFileKind, safe_name: str, source_path: Path, mime_type: str
    ) -> dict[str, Any]:
        """Commit a file this server already holds as a NEW object; return its ref.

        For a source that arrives outside the chunked upload (a replaced case
        study). The key is minted fresh on every call and never overwrites:
        the object it replaces may be a deduplicated rubric asset other
        sessions point at. ``source_path`` is consumed (moved or deleted) on
        success; on failure the caller still owns it.
        """

    async def delete_committed_object(self, storage_ref: dict[str, Any]) -> bool:
        """Delete one already-committed object this deployment owns.

        Returns ``True`` once the object is confirmed gone — "already gone"
        counts. Returns ``False`` when ``storage_ref`` names a provider/key
        this backend does not own, so the caller can fall back to its own
        cleanup. Raises on any failure that may leave the object still present.
        """

    def public_url_for_key(self, key: str) -> str:
        """A URL the browser can read the object from."""

    def playback_url(self, storage_ref: dict[str, Any]) -> str | None:
        """The URL the browser plays a committed object from, *right now*.

        A read-time capability, never persisted: on a cloud backend it is a
        time-limited signature, so it is minted whenever a session is served
        rather than stored at commit, where it would expire. ``None`` when the
        ref is not this backend's (a deployment that switched backends), so the
        caller keeps whatever it already has.
        """

    async def materialize(self, storage_ref: dict[str, Any]) -> Path:
        """Return a local path holding the object's bytes, fetching if needed."""

    async def prepare_session_sources(self, session: dict[str, Any]) -> dict[str, Any]:
        """Point the session's source files at local paths a worker can open."""


def build_object_key(
    *, object_prefix: str, session_id: str, kind: SourceFileKind, safe_name: str, position: int | None = None
) -> str:
    """``position`` keeps the recordings of one joined upload apart: different
    names can sanitise to one, and one name can be used twice."""
    prefix = f"{object_prefix}/" if object_prefix else ""
    name = safe_name if position is None else f"{position:02d}-{safe_name}"
    return f"{prefix}sessions/{session_id}/source/{kind}/{name}"


def build_replacement_object_key(
    *, object_prefix: str, session_id: str, kind: SourceFileKind, safe_name: str
) -> str:
    """A key no earlier object of this session can hold: the usual key with a
    random segment before the file name, so a replacement never overwrites."""
    return build_object_key(
        object_prefix=object_prefix, session_id=session_id, kind=kind, safe_name=f"{uuid4().hex[:12]}/{safe_name}"
    )


def build_storage_ref(
    *,
    provider: str,
    bucket: str | None,
    key: str,
    uri: str,
    size_bytes: int,
    mime_type: str,
    digest: str,
    local_path: str | None = None,
    etag: str | None = None,
    generation: str | None = None,
) -> dict[str, Any]:
    """The canonical committed-object record persisted on a session."""
    return {
        "provider": provider,
        "bucket": bucket,
        "key": key,
        "uri": uri,
        "localPath": local_path,
        "sizeBytes": size_bytes,
        "mimeType": mime_type,
        "checksumSha256": digest,
        "etag": etag or digest,
        "generation": generation,
        "status": UploadStatus.COMMITTED,
        "committedAt": utc_now_iso(),
    }


def source_is_purged(file_meta: dict[str, Any]) -> bool:
    """True when retention has claimed (``purgedAt``) this source: there is
    nothing to prepare, and a path must never be written back onto it."""
    return bool(file_meta.get("purgedAt"))


def hash_path(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def find_upload_file(upload: dict[str, Any], file_id: str) -> dict[str, Any]:
    for file_record in upload.get("files") or []:
        if str(file_record.get("fileId")) == str(file_id):
            return file_record
    raise AppError("Upload file not found.", status_code=404)


def mark_file_committed(
    file_record: dict[str, Any],
    storage_ref: dict[str, Any],
    expected_size: int,
) -> None:
    file_record["status"] = UploadStatus.COMMITTED
    file_record["uploadedBytes"] = expected_size
    file_record["storageRef"] = storage_ref


__all__ = [
    "IngestProgress",
    "ObjectStorage",
    "OpenSource",
    "PreparedUploadFile",
    "SourceFileKind",
    "build_object_key",
    "build_replacement_object_key",
    "build_storage_ref",
    "find_upload_file",
    "hash_path",
    "mark_file_committed",
]
