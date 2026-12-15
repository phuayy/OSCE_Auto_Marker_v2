"""Importing a recording from Google Drive: the server pulls the bytes itself.

The browser reserves the upload as usual (the video declared with the size and
name Drive reports), sends the small case-study PDF, then asks the server to
fetch the video from Drive. The server streams it into the same part ledger a
browser transfer fills, so ``complete``, assembly, the checksum, ffprobe and
everything after it are unchanged — only who sends the bytes differs, and the
user's own connection is out of the path.

Drive itself is replaced by ``FakeDrive``; the HTTP client is covered by
``test_google_drive_client.py``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.exceptions import AppError
from app.domain.enums import UploadStatus
from app.schemas.uploads import DriveImportRequest, InitiateUploadRequest
from app.services.google_drive import DRIVE_FOLDER_MIME_TYPE, DriveFile
from tests.test_routes import build_test_client
from tests.test_session_maintenance import _init

MB = 1024 * 1024
FILE_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz_-012"
FOLDER_ID = "1nvP7EfJ_O-CM44Pz6VhcyDpNVwnrR9hQ"
TOKEN = "ya29.user-token"
VIDEO = (b"A" * MB) + (b"B" * MB) + (b"C" * (MB // 2))
CASE_STUDY = b"%PDF-1.4 case"


class FakeDrive:
    """Drive as the import flow sees it: metadata, folder listings, a byte stream."""

    def __init__(self, files: dict[str, tuple[DriveFile, bytes]], folders: dict[str, list[str]] | None = None):
        self.files = files
        self.folders = folders or {}
        self.offsets: list[int] = []
        self.tokens: list[str | None] = []
        # Raise after this many bytes of the next stream (one-shot).
        self.fail_after: int | None = None

    async def get_file(self, file_id: str, *, access_token: str | None = None) -> DriveFile:
        self.tokens.append(access_token)
        if file_id in self.folders:
            return DriveFile(id=file_id, name="OSCE day 1", mime_type=DRIVE_FOLDER_MIME_TYPE, size_bytes=None)
        if file_id not in self.files:
            raise AppError("File not found in Google Drive, or not shared with the signed-in Google account.", 404)
        return self.files[file_id][0]

    async def list_folder(self, folder_id: str, *, access_token: str | None = None) -> list[DriveFile]:
        self.tokens.append(access_token)
        return [self.files[item][0] for item in self.folders[folder_id]]

    async def stream(self, file_id: str, *, access_token: str | None = None, offset: int = 0):
        self.tokens.append(access_token)
        self.offsets.append(offset)
        data = self.files[file_id][1][offset:]
        fail_after, self.fail_after = self.fail_after, None
        sent = 0
        step = 300 * 1024
        for start in range(0, len(data), step):
            if fail_after is not None and sent >= fail_after:
                raise AppError("The download from Google Drive was interrupted. Try again.", status_code=502)
            chunk = data[start : start + step]
            sent += len(chunk)
            yield chunk


def _drive_video(file_id: str = FILE_ID, *, name: str = "station-3.mp4", data: bytes = VIDEO, **overrides) -> tuple[DriveFile, bytes]:
    fields = {"id": file_id, "name": name, "mime_type": "video/mp4", "size_bytes": len(data), "sha256": None}
    fields.update(overrides)
    return DriveFile(**fields), data


def _client(tmp_path: Path, drive: FakeDrive | None = None, **overrides) -> tuple[TestClient, dict[str, str]]:
    client = build_test_client(tmp_path, upload_part_size_mb=1, google_drive_import_enabled=True, **overrides)
    container = client.app.state.container
    container.async_uploads.drive = drive or FakeDrive({FILE_ID: _drive_video()})
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    return client, {"Authorization": f"Bearer {token}"}


def _no_probe(container) -> None:
    async def duration(_path: Any) -> float:
        return 12.0

    container.media.get_video_duration_seconds = duration


async def _initiate(container, *, video_size: int = len(VIDEO)) -> tuple[str, str, str]:
    """Reserve an upload and send the case study; returns (upload, video file, session) ids."""
    initiated = await container.async_uploads.initiate(
        InitiateUploadRequest(
            autoProcess=False,
            files=[
                {"kind": "video", "originalName": "station-3.mp4", "mimeType": "video/mp4", "sizeBytes": video_size},
                {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf",
                 "sizeBytes": len(CASE_STUDY)},
            ],
        )
    )
    upload_id = initiated["uploadId"]
    video = next(item for item in initiated["fileUploads"] if item["kind"] == "video")
    case_study = next(item for item in initiated["fileUploads"] if item["kind"] == "caseStudy")
    await container.async_uploads.put_part(upload_id, case_study["fileId"], 1, CASE_STUDY)
    return upload_id, video["fileId"], initiated["session"]["id"]


def _request(**overrides) -> DriveImportRequest:
    fields = {"driveFileId": FILE_ID, "accessToken": TOKEN, "complete": True}
    fields.update(overrides)
    return DriveImportRequest(**fields)


async def _settled_session(container, session_id: str) -> dict:
    for _ in range(500):
        session = await container.sessions.read(session_id)
        if session["status"] in {"uploaded", "queued", "failed"}:
            return session
        await asyncio.sleep(0.01)
    raise AssertionError("upload never settled")


def _video_record(upload: dict) -> dict:
    return next(item for item in upload["files"] if item["kind"] == "video")


# --------------------------------------------------------------------------
# The import itself
# --------------------------------------------------------------------------


def test_an_imported_video_is_committed_byte_for_byte(tmp_path) -> None:
    client, _ = _client(tmp_path)
    container = client.app.state.container
    _no_probe(container)

    async def run() -> tuple[dict, dict]:
        upload_id, file_id, session_id = await _initiate(container)
        started = await container.async_uploads.start_import(upload_id, file_id, _request())
        assert _video_record(started["upload"])["import"]["status"] == "running"
        await container.async_uploads.drain_imports()
        session = await _settled_session(container, session_id)
        return session, await container.async_uploads.repository.read(upload_id)

    session, upload = asyncio.run(run())

    assert session["status"] == "uploaded", session.get("error")
    assert Path(session["files"]["video"]["absolutePath"]).read_bytes() == VIDEO
    assert upload["status"] == UploadStatus.COMMITTED
    assert _video_record(upload)["import"]["status"] == "succeeded"
    drive = container.async_uploads.drive
    assert drive.offsets == [0]
    assert set(drive.tokens) == {TOKEN}


def test_the_users_token_is_never_stored(tmp_path) -> None:
    client, _ = _client(tmp_path)
    container = client.app.state.container
    _no_probe(container)

    async def run() -> tuple[dict, dict]:
        upload_id, file_id, session_id = await _initiate(container)
        await container.async_uploads.start_import(upload_id, file_id, _request())
        await container.async_uploads.drain_imports()
        await _settled_session(container, session_id)
        return await container.async_uploads.repository.read(upload_id), await container.sessions.read(session_id)

    upload, session = asyncio.run(run())

    assert TOKEN not in repr(upload)
    assert TOKEN not in repr(session)


def test_without_complete_the_file_is_received_but_not_assembled(tmp_path) -> None:
    client, _ = _client(tmp_path)
    container = client.app.state.container

    async def run() -> dict:
        upload_id, file_id, _ = await _initiate(container)
        await container.async_uploads.start_import(upload_id, file_id, _request(complete=False))
        await container.async_uploads.drain_imports()
        return await container.async_uploads.repository.read(upload_id)

    upload = asyncio.run(run())

    record = _video_record(upload)
    assert upload["status"] == UploadStatus.UPLOADING
    assert record["uploadedBytes"] == len(VIDEO)
    assert [part["partNumber"] for part in record["parts"]] == [1, 2, 3]
    assert record["import"]["status"] == "succeeded"


def test_an_import_resumes_after_the_parts_already_stored(tmp_path) -> None:
    client, _ = _client(tmp_path)
    container = client.app.state.container
    _no_probe(container)

    async def run() -> dict:
        upload_id, file_id, session_id = await _initiate(container)
        await container.async_uploads.put_part(upload_id, file_id, 1, VIDEO[:MB])
        await container.async_uploads.start_import(upload_id, file_id, _request())
        await container.async_uploads.drain_imports()
        return await _settled_session(container, session_id)

    session = asyncio.run(run())

    assert container.async_uploads.drive.offsets == [MB]
    assert Path(session["files"]["video"]["absolutePath"]).read_bytes() == VIDEO


def test_a_broken_download_fails_the_import_and_a_retry_finishes_it(tmp_path) -> None:
    drive = FakeDrive({FILE_ID: _drive_video()})
    drive.fail_after = MB + 1
    client, _ = _client(tmp_path, drive)
    container = client.app.state.container
    _no_probe(container)

    async def run() -> tuple[dict, dict]:
        upload_id, file_id, session_id = await _initiate(container)
        await container.async_uploads.start_import(upload_id, file_id, _request())
        await container.async_uploads.drain_imports()
        failed = await container.async_uploads.repository.read(upload_id)
        await container.async_uploads.start_import(upload_id, file_id, _request())
        await container.async_uploads.drain_imports()
        return failed, await _settled_session(container, session_id)

    failed, session = asyncio.run(run())

    record = _video_record(failed)
    assert record["import"]["status"] == "failed"
    assert "interrupted" in record["import"]["error"]
    # The upload itself stays open for the retry.
    assert failed["status"] == UploadStatus.UPLOADING
    # Part 1 survived, so the retry asked Drive for the rest only.
    assert drive.offsets == [0, MB]
    assert session["status"] == "uploaded", session.get("error")
    assert Path(session["files"]["video"]["absolutePath"]).read_bytes() == VIDEO


def test_a_drive_file_larger_than_it_said_is_refused(tmp_path) -> None:
    drive = FakeDrive({FILE_ID: (_drive_video()[0], VIDEO + b"extra")})
    client, _ = _client(tmp_path, drive)
    container = client.app.state.container

    async def run() -> dict:
        upload_id, file_id, _ = await _initiate(container)
        await container.async_uploads.start_import(upload_id, file_id, _request())
        await container.async_uploads.drain_imports()
        return await container.async_uploads.repository.read(upload_id)

    upload = asyncio.run(run())

    assert _video_record(upload)["import"]["status"] == "failed"
    assert upload["status"] != UploadStatus.COMMITTED


def test_a_drive_file_whose_size_differs_from_the_declaration_is_refused_up_front(tmp_path) -> None:
    client, _ = _client(tmp_path)
    container = client.app.state.container

    async def run() -> None:
        upload_id, file_id, _ = await _initiate(container, video_size=len(VIDEO) - 1)
        await container.async_uploads.start_import(upload_id, file_id, _request())

    with pytest.raises(AppError) as caught:
        asyncio.run(run())

    assert caught.value.status_code == 409
    assert container.async_uploads.drive.offsets == []


def test_aborting_the_upload_stops_the_import(tmp_path) -> None:
    drive = FakeDrive({FILE_ID: _drive_video()})
    client, _ = _client(tmp_path, drive)
    container = client.app.state.container
    service = container.async_uploads
    original_stream = drive.stream

    async def run() -> dict:
        upload_id, file_id, _ = await _initiate(container)

        async def stream_then_abort(file_id_: str, *, access_token=None, offset=0):
            sent = 0
            async for chunk in original_stream(file_id_, access_token=access_token, offset=offset):
                yield chunk
                sent += len(chunk)
                if sent > MB:
                    await service.abort(upload_id)

        drive.stream = stream_then_abort
        await service.start_import(upload_id, file_id, _request())
        await service.drain_imports()
        return await service.repository.read(upload_id)

    upload = asyncio.run(run())

    assert upload["status"] == UploadStatus.ABORTED
    assert _video_record(upload)["import"]["status"] == "failed"


def test_an_import_a_restart_cut_short_is_marked_failed(tmp_path) -> None:
    client, _ = _client(tmp_path)
    container = client.app.state.container
    service = container.async_uploads

    async def run() -> dict:
        upload_id, file_id, _ = await _initiate(container)
        upload = await service.repository.read(upload_id)
        _video_record(upload)["import"] = {"source": "google_drive", "driveFileId": FILE_ID, "status": "running"}
        await service.repository.write(upload)
        await service.recover_interrupted_imports()
        return await service.repository.read(upload_id)

    upload = asyncio.run(run())

    record = _video_record(upload)
    assert record["import"]["status"] == "failed"
    assert "restart" in record["import"]["error"].lower()


# --------------------------------------------------------------------------
# HTTP surface
# --------------------------------------------------------------------------


def _initiate_http(client: TestClient, headers: dict[str, str]) -> tuple[str, str]:
    response = client.post(
        "/api/uploads/initiate",
        headers=headers,
        json={
            "workflow": "standard",
            "autoProcess": False,
            "files": [
                {"kind": "video", "originalName": "station-3.mp4", "mimeType": "video/mp4", "sizeBytes": len(VIDEO)},
                {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf",
                 "sizeBytes": len(CASE_STUDY)},
            ],
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    video = next(item for item in body["fileUploads"] if item["kind"] == "video")
    return body["uploadId"], video["fileId"]


def test_the_import_route_answers_202_and_reports_the_import(tmp_path) -> None:
    client, headers = _client(tmp_path)
    service = client.app.state.container.async_uploads
    spawned: list[Any] = []

    def capture(coro, *, name):
        spawned.append(name)
        coro.close()

    service._background_tasks.spawn = capture
    upload_id, file_id = _initiate_http(client, headers)

    response = client.post(
        f"/api/uploads/{upload_id}/files/{file_id}/import",
        headers=headers,
        json={"driveFileId": FILE_ID, "accessToken": TOKEN},
    )

    assert response.status_code == 202, response.text
    record = _video_record(response.json()["upload"])
    assert record["import"]["status"] == "running"
    assert record["import"]["driveFileId"] == FILE_ID
    assert len(spawned) == 1
    status = client.get(f"/api/uploads/{upload_id}", headers=headers).json()["upload"]
    assert _video_record(status)["import"]["status"] == "running"


def test_the_import_route_refuses_a_malformed_drive_id(tmp_path) -> None:
    client, headers = _client(tmp_path)
    upload_id, file_id = _initiate_http(client, headers)

    response = client.post(
        f"/api/uploads/{upload_id}/files/{file_id}/import",
        headers=headers,
        json={"driveFileId": "../../etc", "accessToken": TOKEN},
    )

    assert response.status_code in {400, 422}


def test_drive_routes_are_off_unless_enabled(tmp_path) -> None:
    client = build_test_client(tmp_path, upload_part_size_mb=1)
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    upload_id, file_id = _initiate_http(client, headers)

    resolve = client.post("/api/uploads/drive/resolve", headers=headers, json={"reference": FILE_ID})
    imported = client.post(
        f"/api/uploads/{upload_id}/files/{file_id}/import",
        headers=headers,
        json={"driveFileId": FILE_ID, "accessToken": TOKEN},
    )
    limits = client.get("/api/uploads/limits", headers=headers).json()

    assert resolve.status_code == 404
    assert imported.status_code == 404
    assert limits["googleDrive"]["enabled"] is False


def test_limits_tell_the_browser_how_to_open_the_picker(tmp_path) -> None:
    client, headers = _client(
        tmp_path,
        google_oauth_client_id="123-abc.apps.googleusercontent.com",
        google_picker_api_key="browser-key",
        google_cloud_project_number="123456",
    )

    drive = client.get("/api/uploads/limits", headers=headers).json()["googleDrive"]

    assert drive == {
        "enabled": True,
        "clientId": "123-abc.apps.googleusercontent.com",
        "pickerApiKey": "browser-key",
        "appId": "123456",
        "scope": "https://www.googleapis.com/auth/drive.readonly",
    }


def test_resolving_a_file_link_describes_the_file(tmp_path) -> None:
    client, headers = _client(tmp_path)

    response = client.post(
        "/api/uploads/drive/resolve",
        headers=headers,
        json={"reference": f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing", "accessToken": TOKEN},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["folder"] is None
    assert body["files"] == [
        {
            "driveFileId": FILE_ID,
            "name": "station-3.mp4",
            "mimeType": "video/mp4",
            "sizeBytes": len(VIDEO),
            "sha256": None,
            "acceptable": True,
            "reason": None,
        }
    ]


def test_resolving_a_folder_lists_what_can_and_cannot_be_imported(tmp_path) -> None:
    files = {
        "A" * 20: _drive_video("A" * 20, name="station-1.mp4"),
        "B" * 20: _drive_video("B" * 20, name="station-2.MOV", mime_type="video/quicktime"),
        "C" * 20: _drive_video("C" * 20, name="marking guide.pdf", mime_type="application/pdf"),
        "D" * 20: (DriveFile(id="D" * 20, name="Notes", mime_type="application/vnd.google-apps.document",
                             size_bytes=None), b""),
        "E" * 20: _drive_video("E" * 20, name="huge.mp4", data=b"", size_bytes=10 * 1024 * MB),
    }
    drive = FakeDrive(files, folders={FOLDER_ID: list(files)})
    client, headers = _client(tmp_path, drive)

    response = client.post(
        "/api/uploads/drive/resolve",
        headers=headers,
        json={"reference": f"https://drive.google.com/drive/folders/{FOLDER_ID}", "accessToken": TOKEN},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["folder"] == {"id": FOLDER_ID, "name": "OSCE day 1"}
    verdicts = {item["name"]: (item["acceptable"], item["reason"]) for item in body["files"]}
    assert verdicts["station-1.mp4"] == (True, None)
    assert verdicts["station-2.MOV"] == (True, None)
    assert verdicts["marking guide.pdf"][0] is False
    assert verdicts["Notes"][0] is False
    assert verdicts["huge.mp4"][0] is False
    assert "limit" in verdicts["huge.mp4"][1]


def test_resolving_something_that_is_not_a_drive_link_is_a_400(tmp_path) -> None:
    client, headers = _client(tmp_path)

    response = client.post(
        "/api/uploads/drive/resolve",
        headers=headers,
        json={"reference": "http://169.254.169.254/latest/meta-data"},
    )

    assert response.status_code == 400
    assert client.app.state.container.async_uploads.drive.tokens == []


# --------------------------------------------------------------------------
# The page must be allowed to load Google's sign-in and Picker
# --------------------------------------------------------------------------


def _directives(policy: str) -> dict[str, list[str]]:
    parsed = {}
    for directive in policy.split(";"):
        name, *values = directive.strip().split()
        parsed[name] = values
    return parsed


def test_the_csp_admits_google_sign_in_and_the_picker_only_when_enabled(tmp_path) -> None:
    from app.core.security_headers import DEFAULT_CONTENT_SECURITY_POLICY, build_content_security_policy

    enabled = build_test_client(tmp_path / "on", google_drive_import_enabled=True).app.state.container.settings
    disabled = build_test_client(tmp_path / "off").app.state.container.settings

    assert build_content_security_policy(disabled) == DEFAULT_CONTENT_SECURITY_POLICY
    policy = _directives(build_content_security_policy(enabled))
    assert "https://apis.google.com" in policy["script-src"]
    assert "https://accounts.google.com" in policy["script-src"]
    assert "https://docs.google.com" in policy["frame-src"]
    assert "https://www.googleapis.com" in policy["connect-src"]
    # Everything else stays as strict as the default.
    assert policy["object-src"] == ["'none'"]
    assert policy["frame-ancestors"] == ["'none'"]
    assert "'unsafe-inline'" not in policy["script-src"]


# --------------------------------------------------------------------------
# GCS backend: the server writes the object at the key it minted
# --------------------------------------------------------------------------


class _Writer:
    def __init__(self, bucket, name: str, content_type: str) -> None:
        self.bucket, self.name, self.content_type = bucket, name, content_type
        self.buffer = bytearray()

    def write(self, data: bytes) -> int:
        self.buffer.extend(data)
        return len(data)

    def close(self) -> None:
        self.bucket.receive_direct_upload(self.name, bytes(self.buffer), self.content_type)


def _gcs_with_writable_blobs(tmp_path: Path, monkeypatch):
    from tests.test_gcs_upload_lifecycle import FakeBlob, _gcs_container

    def open_blob(self, mode="rb", content_type=None, **_kwargs):
        assert mode == "wb"
        return _Writer(self.bucket, self.name, content_type)

    monkeypatch.setattr(FakeBlob, "open", open_blob, raising=False)
    container, bucket = _gcs_container(tmp_path, monkeypatch, google_drive_import_enabled=True)
    container.async_uploads.drive = FakeDrive({FILE_ID: _drive_video()})
    return container, bucket


def test_on_gcs_an_imported_video_lands_in_the_bucket_and_commits(tmp_path, monkeypatch) -> None:
    container, bucket = _gcs_with_writable_blobs(tmp_path, monkeypatch)

    async def run() -> dict:
        await _init(container)
        initiated = await container.async_uploads.initiate(
            InitiateUploadRequest(
                autoProcess=False,
                files=[
                    {"kind": "video", "originalName": "station-3.mp4", "mimeType": "video/mp4", "sizeBytes": len(VIDEO)},
                    {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf",
                     "sizeBytes": len(CASE_STUDY)},
                ],
            )
        )
        upload_id = initiated["uploadId"]
        case_study = next(item for item in initiated["fileUploads"] if item["kind"] == "caseStudy")
        video = next(item for item in initiated["fileUploads"] if item["kind"] == "video")
        bucket.receive_direct_upload(case_study["key"], CASE_STUDY, "application/pdf")
        await container.async_uploads.start_import(upload_id, video["fileId"], _request())
        await container.async_uploads.drain_imports()
        await _settled_session(container, initiated["session"]["id"])
        return await container.async_uploads.repository.read(upload_id)

    upload = asyncio.run(run())

    record = _video_record(upload)
    assert upload["status"] == UploadStatus.COMMITTED, record.get("import")
    assert bucket.objects[record["key"]].data == VIDEO


def test_on_gcs_a_short_download_creates_no_object(tmp_path, monkeypatch) -> None:
    container, bucket = _gcs_with_writable_blobs(tmp_path, monkeypatch)
    container.async_uploads.drive.files[FILE_ID] = (_drive_video()[0], VIDEO[:-10])

    async def run() -> dict:
        await _init(container)
        initiated = await container.async_uploads.initiate(
            InitiateUploadRequest(
                autoProcess=False,
                files=[
                    {"kind": "video", "originalName": "station-3.mp4", "mimeType": "video/mp4", "sizeBytes": len(VIDEO)},
                    {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf",
                     "sizeBytes": len(CASE_STUDY)},
                ],
            )
        )
        upload_id = initiated["uploadId"]
        video = next(item for item in initiated["fileUploads"] if item["kind"] == "video")
        await container.async_uploads.start_import(upload_id, video["fileId"], _request(complete=False))
        await container.async_uploads.drain_imports()
        return await container.async_uploads.repository.read(upload_id)

    upload = asyncio.run(run())

    record = _video_record(upload)
    assert record["import"]["status"] == "failed"
    assert record["key"] not in bucket.objects
