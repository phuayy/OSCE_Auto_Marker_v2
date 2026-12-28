"""A Drive import on GCS, through google's own ``BlobWriter`` (follow-up to audit F6).

``BlobWriter`` is an ``io.BufferedIOBase``: one that is merely dropped is closed
by garbage collection, and closing it uploads what is left and *finalises* the
object. So an import stopped half way left a truncated recording in the bucket
after the cleanup had run. Only the HTTP layer is faked here, because a
hand-written writer without that behaviour is what hid the defect.
"""
from __future__ import annotations

import asyncio
import base64
import json
import threading

import google_crc32c
import pytest
import requests
from google.auth.credentials import AnonymousCredentials
from google.cloud import storage

from app.core.exceptions import AppError
from app.domain.enums import UploadStatus
from app.schemas.uploads import CompleteUploadRequest, InitiateUploadRequest
from tests.test_direct_upload_cancel import ENDINGS, _end, _expire
from tests.test_drive_import import CASE_STUDY, FILE_ID, VIDEO, FakeDrive, _drive_video, _request, _video_record
from tests.test_gcs_upload_lifecycle import FakeBlob, FakeBucket, _gcs_container, _init_gcs, _until_settled


class _Http:
    """The resumable-upload endpoints, as the google client's HTTP session."""

    is_mtls = False

    def __init__(self, bucket: FakeBucket) -> None:
        self.bucket = bucket
        self.received: dict[str, bytes] = {}
        self.fail_final = False
        self.sending = threading.Event()
        self.hold: threading.Event | None = None

    def request(self, method, url, data=None, headers=None, **_kwargs):
        headers = {str(k).lower(): v for k, v in (headers or {}).items()}
        response = requests.Response()
        response.status_code, response._content = 200, b""
        if method == "POST":
            name = json.loads(data)["name"]
            uri = f"https://storage.example.invalid/resumable?name={name}&upload_id=secret-{len(self.bucket.sessions)}"
            self.bucket.sessions[uri] = {"name": name, "state": "open", "server": True}
            self.received[uri] = b""
            response.headers["location"] = uri
            return response
        assert method == "PUT"
        self.sending.set()
        if self.hold is not None:
            self.hold.wait(10)
        session = self.bucket.sessions[url]
        if session["state"] == "cancelled":
            response.status_code = 499
            return response
        body = data if isinstance(data, bytes) else data.read()
        final = not headers["content-range"].endswith("/*")
        if final and self.fail_final:
            response.status_code = 403
            return response
        self.received[url] += body
        if not final:
            response.status_code = 308
            response.headers["range"] = f"bytes=0-{len(self.received[url]) - 1}"
            return response
        session["state"] = "finished"
        self.bucket.store(session["name"], self.received[url], "video/mp4")
        digest = base64.b64encode(google_crc32c.Checksum(self.received[url]).digest()).decode()
        response._content = json.dumps({"name": session["name"], "crc32c": digest}).encode()
        return response


class _PausingDrive(FakeDrive):
    """Streams the video, stopping at ``park`` bytes until released."""

    def __init__(self, park: int | None = None) -> None:
        super().__init__({FILE_ID: _drive_video()})
        self.park = park
        self.parked = asyncio.Event()
        self.go = asyncio.Event()

    async def stream(self, file_id, *, access_token=None, offset=0):
        sent = 0
        async for chunk in super().stream(file_id, access_token=access_token, offset=offset):
            if self.park is not None and sent >= self.park and not self.go.is_set():
                self.parked.set()
                await self.go.wait()
            sent += len(chunk)
            yield chunk


class _Flow:
    def __init__(self, tmp_path, monkeypatch) -> None:
        self.container, self.bucket = _gcs_container(
            tmp_path, monkeypatch, google_drive_import_enabled=True, upload_part_size_mb=1
        )
        self.http = _Http(self.bucket)
        self.writers: list = []
        client = storage.Client(project="p", credentials=AnonymousCredentials(), _http=self.http)
        writers = self.writers

        def open_blob(blob, mode="rb", **kwargs):
            writer = client.bucket("osce-test").blob(blob.name).open(mode, **kwargs)
            writers.append(writer)
            return writer

        monkeypatch.setattr(FakeBlob, "open", open_blob, raising=False)
        self.service = self.container.async_uploads

    async def start(self, drive, **request) -> None:
        await _init_gcs(self.container)
        answer = await self.service.initiate(InitiateUploadRequest(
            autoProcess=False,
            files=[
                {"kind": "video", "originalName": "s.mp4", "mimeType": "video/mp4", "sizeBytes": len(VIDEO)},
                {"kind": "caseStudy", "originalName": "c.pdf", "mimeType": "application/pdf",
                 "sizeBytes": len(CASE_STUDY)},
            ],
        ))
        files = {item["kind"]: item for item in answer["fileUploads"]}
        self.upload_id, self.session_id = answer["uploadId"], answer["session"]["id"]
        self.file_id, self.key = files["video"]["fileId"], files["video"]["key"]
        self.browser_uri = files["video"]["uploadUrl"]
        self.bucket.receive_direct_upload(files["caseStudy"]["key"], CASE_STUDY, "application/pdf")
        await self.start_import(drive, **request)

    async def start_import(self, drive, **request) -> None:
        self.service.drive = drive
        await self.service.start_import(self.upload_id, self.file_id, _request(**request))
        if drive.park is not None:
            await asyncio.wait_for(drive.parked.wait(), 10)

    def collect_writers(self) -> None:
        """What garbage collection does to a dropped writer, without waiting for it."""
        for writer in self.writers:
            try:
                writer.close()
            except Exception:  # noqa: BLE001 - __del__ swallows it too
                pass

    @property
    def server_sessions(self) -> list[str]:
        return [s["state"] for s in self.bucket.sessions.values() if s.get("server")]


# --- a stopped import leaves nothing behind --------------------------------


@pytest.mark.parametrize("cancel", ["works", "unavailable"])
@pytest.mark.parametrize("how", ENDINGS)
def test_an_import_stopped_half_way_leaves_no_truncated_video(tmp_path, monkeypatch, how, cancel) -> None:
    flow = _Flow(tmp_path, monkeypatch)
    monkeypatch.setattr("app.storage.gcs._CANCEL_RETRY_SECONDS", 0)

    async def run() -> None:
        drive = _PausingDrive(park=1300 * 1024)
        await flow.start(drive)
        assert flow.server_sessions == ["open"], "the import should have sent its first chunk"
        if cancel == "unavailable":
            monkeypatch.setattr(flow.container.storage, "_delete_session_uri", lambda _uri: 503)
        await _end(flow.container, how, flow.upload_id, flow.session_id)
        drive.go.set()
        await flow.service.drain_imports()
        flow.collect_writers()

        assert flow.key not in flow.bucket.objects
        assert flow.server_sessions == ["cancelled" if cancel == "works" else "open"]
        await flow.container.shutdown()

    asyncio.run(run())


def test_an_import_whose_source_fails_leaves_no_object_and_can_be_repeated(tmp_path, monkeypatch) -> None:
    flow = _Flow(tmp_path, monkeypatch)

    async def run() -> None:
        drive = _PausingDrive()
        drive.fail_after = 1300 * 1024
        await flow.start(drive)
        await flow.service.drain_imports()
        flow.collect_writers()
        assert flow.key not in flow.bucket.objects
        assert flow.server_sessions == ["cancelled"]

        await flow.start_import(_PausingDrive())
        await flow.service.drain_imports()
        assert (await _until_settled(flow.container, flow.session_id))["status"] == "uploaded"
        assert flow.bucket.objects[flow.key].data == VIDEO
        await flow.container.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("busy", ["reading Drive", "writing to the bucket"])
def test_an_import_cancelled_by_shutdown_leaves_no_object(tmp_path, monkeypatch, busy) -> None:
    flow = _Flow(tmp_path, monkeypatch)

    async def run() -> None:
        if busy == "reading Drive":
            await flow.start(_PausingDrive(park=1300 * 1024))
        else:
            flow.http.hold = threading.Event()
            await flow.start(_PausingDrive())
            assert await asyncio.to_thread(flow.http.sending.wait, 10)
        task = next(iter(flow.service._imports.values()))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if flow.http.hold is not None:
            flow.http.hold.set()
            await asyncio.sleep(0.1)  # the write still in its thread ends
        flow.collect_writers()

        assert flow.key not in flow.bucket.objects
        assert flow.server_sessions == ["cancelled"]
        await flow.container.shutdown()

    asyncio.run(run())


def test_a_finalising_request_that_fails_is_not_repeated_by_garbage_collection(tmp_path, monkeypatch) -> None:
    flow = _Flow(tmp_path, monkeypatch)
    flow.http.fail_final = True

    async def run() -> None:
        await flow.start(_PausingDrive())
        await flow.service.drain_imports()
        upload = await flow.service.repository.read(flow.upload_id)
        assert _video_record(upload)["import"]["status"] == "failed"
        flow.http.fail_final = False
        flow.collect_writers()

        assert flow.key not in flow.bucket.objects
        assert flow.server_sessions == ["cancelled"]
        await flow.container.shutdown()

    asyncio.run(run())


# --- completing and importing exclude each other ---------------------------


def test_an_upload_is_not_completed_while_a_file_is_being_imported(tmp_path, monkeypatch) -> None:
    """The second import would replace the video the session had just committed."""
    flow = _Flow(tmp_path, monkeypatch)

    async def run() -> None:
        await flow.start(_PausingDrive(), complete=False)
        await flow.service.drain_imports()
        again = _PausingDrive(park=1300 * 1024)
        await flow.start_import(again, complete=False)

        with pytest.raises(AppError) as refused:
            await flow.service.complete(flow.upload_id, CompleteUploadRequest())
        assert refused.value.status_code == 409
        assert "Google Drive" in refused.value.message

        again.go.set()
        await flow.service.drain_imports()
        await flow.service.complete(flow.upload_id, CompleteUploadRequest())
        session = await _until_settled(flow.container, flow.session_id)
        await flow.service._background_tasks.drain()
        ref = session["files"]["video"]["storageRef"]
        assert str(ref["generation"]) == str(flow.bucket.objects[flow.key].generation)
        await flow.container.shutdown()

    asyncio.run(run())


def _lose_the_write_that_says(flow, monkeypatch, status: str) -> None:
    write = flow.service.repository.write

    async def failing(upload):
        if (_video_record(upload).get("import") or {}).get("status") == status:
            raise RuntimeError("database is locked")
        await write(upload)

    monkeypatch.setattr(flow.service.repository, "write", failing)


def test_a_finished_import_completes_even_if_its_success_was_not_recorded(tmp_path, monkeypatch) -> None:
    flow = _Flow(tmp_path, monkeypatch)
    _lose_the_write_that_says(flow, monkeypatch, "succeeded")

    async def run() -> None:
        await flow.start(_PausingDrive())
        await flow.service.drain_imports()

        assert (await _until_settled(flow.container, flow.session_id))["status"] == "uploaded"
        await flow.service._background_tasks.drain()
        upload = await flow.service.repository.read(flow.upload_id)
        assert _video_record(upload)["import"]["error"] is None
        await flow.container.shutdown()

    asyncio.run(run())


def test_an_import_whose_failure_was_not_recorded_does_not_block_complete_for_ever(tmp_path, monkeypatch) -> None:
    flow = _Flow(tmp_path, monkeypatch)
    _lose_the_write_that_says(flow, monkeypatch, "failed")

    async def run() -> None:
        drive = _PausingDrive()
        drive.fail_after = 1300 * 1024
        await flow.start(drive)
        await flow.service.drain_imports()

        with pytest.raises(AppError, match="never received"):
            await flow.service.complete(flow.upload_id, CompleteUploadRequest())
        await flow.start_import(_PausingDrive())
        await flow.service.drain_imports()
        assert (await _until_settled(flow.container, flow.session_id))["status"] == "uploaded"
        await flow.container.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("status", [UploadStatus.ASSEMBLING, UploadStatus.COMMITTED])
@pytest.mark.parametrize("when", ["before", "while Drive is asked"])
def test_an_import_does_not_start_on_an_upload_being_completed(tmp_path, monkeypatch, status, when) -> None:
    flow = _Flow(tmp_path, monkeypatch)

    async def move_on() -> None:
        upload = await flow.service.repository.read(flow.upload_id)
        upload["status"] = status
        await flow.service.repository.write(upload)

    class MovesOn(_PausingDrive):
        async def get_file(self, *args, **kwargs):
            await move_on()
            return await super().get_file(*args, **kwargs)

    async def run() -> None:
        await flow.start(_PausingDrive(), complete=False)
        await flow.service.drain_imports()
        if when == "before":
            await move_on()
        drive = _PausingDrive() if when == "before" else MovesOn()
        with pytest.raises(AppError) as refused:
            await flow.start_import(drive)
        assert refused.value.status_code == 409
        assert drive.offsets == []
        await flow.container.shutdown()

    asyncio.run(run())


# --- the browser's own session, which an import never uses -----------------


@pytest.mark.parametrize("completed_by", ["server", "client"])
def test_the_browsers_unused_session_is_closed_when_an_imported_video_commits(
    tmp_path, monkeypatch, completed_by
) -> None:
    flow = _Flow(tmp_path, monkeypatch)

    async def run() -> None:
        await flow.start(_PausingDrive(), complete=completed_by == "server")
        await flow.service.drain_imports()
        if completed_by == "client":
            await flow.service.complete(flow.upload_id, CompleteUploadRequest())
        assert (await _until_settled(flow.container, flow.session_id))["status"] == "uploaded"
        await flow.service._background_tasks.drain()

        assert flow.bucket.sessions[flow.browser_uri]["state"] == "cancelled"
        upload = await flow.service.repository.read(flow.upload_id)
        assert "upload_id=secret" not in json.dumps(upload)
        assert flow.bucket.objects[flow.key].data == VIDEO
        await flow.container.shutdown()

    asyncio.run(run())


def test_a_session_that_could_not_be_closed_at_commit_is_closed_by_the_expiry_sweep(tmp_path, monkeypatch) -> None:
    flow = _Flow(tmp_path, monkeypatch)
    monkeypatch.setattr("app.storage.gcs._CANCEL_RETRY_SECONDS", 0)
    monkeypatch.setattr(flow.container.storage, "_delete_session_uri", lambda _uri: 503)

    async def run() -> None:
        await flow.start(_PausingDrive())
        await flow.service.drain_imports()
        assert (await _until_settled(flow.container, flow.session_id))["status"] == "uploaded"
        await flow.service._background_tasks.drain()
        monkeypatch.setattr(flow.container.storage, "_delete_session_uri", flow.bucket.cancel_session)

        await _expire(flow.container, flow.upload_id)

        assert flow.bucket.sessions[flow.browser_uri]["state"] == "cancelled"
        assert flow.bucket.objects[flow.key].data == VIDEO, "the session's own video must survive the sweep"
        assert await flow.service.repository.read_all() == []
        await flow.container.shutdown()

    asyncio.run(run())
