"""What an upload's cleanup may delete, and what it must leave.

Two findings from the 2026-12 audit (C1, C2):

* Once ``_assemble_and_dispatch`` has registered the case-study PDF as a rubric
  asset, its object is shared: every later upload of the same PDF is
  deduplicated onto it. A commit that then fails leaves the upload ``failed``,
  and aborting or expiring that upload used to delete every file key it named
  on GCS, the shared case study included, so later sessions pointed at a
  missing object.
* Deleting a session while its upload is ``assembling`` takes the upload row
  with it. The assembly then committed the video, found no upload row, and
  raised before discarding anything, so the student's recording stayed in
  object storage with nothing referring to it.
"""
from __future__ import annotations

import asyncio

from sqlalchemy.exc import OperationalError

from app.core.exceptions import AppError
from app.schemas.uploads import CompleteUploadRequest, InitiateUploadRequest
from app.services.container import create_container
from tests.test_drive_import import FILE_ID, MB, FakeDrive, _client, _drive_video, _gcs_with_writable_blobs, _initiate
from tests.test_drive_import import VIDEO as DRIVE_VIDEO
from tests.test_drive_import import _request as _drive_request
from tests.test_gcs_upload_lifecycle import _gcs_container, _init_gcs, _until_settled, _upload_directly
from tests.test_session_maintenance import _init, _settings

VIDEO = b"v" * 64
PDF = b"%PDF-1.4 fake case study"


def _flaky_once(original):
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("INSERT", {}, Exception("database is locked"))
        return await original(*args, **kwargs)

    return flaky


async def _until_upload_status(service, upload_id: str, status: str) -> dict:
    for _ in range(200):
        upload = await service.repository.read(upload_id)
        if upload["status"] == status:
            return upload
        await asyncio.sleep(0.02)
    raise AssertionError(f"upload never reached {status}: {upload['status']}")


def _capture_assembly_errors(monkeypatch, service) -> list[BaseException]:
    """An exception escaping the background assembly is only logged; record it."""
    errors: list[BaseException] = []
    original = service._assemble_and_dispatch

    async def wrapped(*args, **kwargs):
        try:
            return await original(*args, **kwargs)
        except BaseException as error:  # noqa: BLE001
            errors.append(error)
            raise

    monkeypatch.setattr(service, "_assemble_and_dispatch", wrapped)
    return errors


async def _fail_gcs_commit_after_registration(container, bucket, monkeypatch):
    service = container.async_uploads
    upload_id, session_id, keys = await _upload_directly(container, bucket)
    monkeypatch.setattr(service.videos, "save", _flaky_once(service.videos.save))
    await service.complete(upload_id, CompleteUploadRequest())
    upload = await _until_upload_status(service, upload_id, "failed")
    assert keys["caseStudy"] in bucket.objects
    return upload, keys


async def _next_upload_points_at_a_live_case_study(container, bucket) -> None:
    service = container.async_uploads
    upload_id, session_id, _keys = await _upload_directly(container, bucket)
    await service.complete(upload_id, CompleteUploadRequest())
    session = await _until_settled(container, session_id)
    ref = session["files"]["caseStudy"]["storageRef"]
    assert session["files"]["caseStudy"]["rubricDeduplicated"] is True
    assert ref["key"] in bucket.objects, "the deduplicated case study points at a deleted object"


# --- C1: a registered case study is never an upload's to delete ------------


def test_aborting_a_failed_gcs_upload_keeps_its_registered_case_study(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        upload, keys = await _fail_gcs_commit_after_registration(container, bucket, monkeypatch)

        await container.async_uploads.abort(str(upload["id"]))

        assert keys["caseStudy"] in bucket.objects
        assert keys["video"] not in bucket.objects, "the failed upload's own video is still its to discard"
        await _next_upload_points_at_a_live_case_study(container, bucket)
        await container.shutdown()

    asyncio.run(_run())


def test_expiring_a_failed_gcs_upload_keeps_its_registered_case_study(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        upload, keys = await _fail_gcs_commit_after_registration(container, bucket, monkeypatch)
        service = container.async_uploads

        upload["expiresAt"] = "2000-01-01T00:00:00+00:00"
        await service.repository.write(upload)
        await service.recover_expired_uploads()

        assert keys["caseStudy"] in bucket.objects
        assert keys["video"] not in bucket.objects
        await _next_upload_points_at_a_live_case_study(container, bucket)
        await container.shutdown()

    asyncio.run(_run())


def test_a_retried_local_assembly_that_fails_keeps_the_registered_case_study(tmp_path, monkeypatch) -> None:
    """Local: the first attempt registers the case study and fails at commit;
    the retry re-commits the same key and is then rejected. Discarding what the
    retry committed must not take the asset's file with it."""

    async def _run() -> None:
        container = create_container(_settings(tmp_path))
        await _init(container)
        service = container.async_uploads

        async def ok(*_a, **_k):
            return None

        monkeypatch.setattr(service, "_validate_committed_video", ok)
        monkeypatch.setattr(service, "_validate_committed_case_study", ok)
        monkeypatch.setattr(service.videos, "save", _flaky_once(service.videos.save))
        initiated = await service.initiate(InitiateUploadRequest(autoProcess=False, files=[
            {"kind": "video", "originalName": "station.mp4", "mimeType": "video/mp4", "sizeBytes": len(VIDEO)},
            {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf", "sizeBytes": len(PDF)},
        ]))
        upload_id = initiated["uploadId"]
        files = {f["kind"]: f["fileId"] for f in initiated["fileUploads"]}
        await service.put_part(upload_id, files["video"], 1, VIDEO)
        await service.put_part(upload_id, files["caseStudy"], 1, PDF)
        await service.complete(upload_id, CompleteUploadRequest())
        await _until_upload_status(service, upload_id, "failed")
        await service._background_tasks.drain()

        async def rejected(*_a, **_k):
            raise AppError("This recording cannot be read.", status_code=422)

        monkeypatch.setattr(service, "_validate_committed_video", rejected)
        await service.complete(upload_id, CompleteUploadRequest())
        await service._background_tasks.drain()
        await _until_upload_status(service, upload_id, "failed")

        root = container.settings.object_storage_root
        case_studies = [p for p in root.rglob("*") if p.is_file() and p.suffix == ".pdf"]
        assert case_studies, "the registered case-study asset's file was deleted"
        await container.shutdown()

    asyncio.run(_run())


# --- C2: a session deleted mid-assembly leaves no recording behind ----------


def test_local_delete_during_assembly_leaves_no_video_behind(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container = create_container(_settings(tmp_path))
        await _init(container)
        service = container.async_uploads
        errors = _capture_assembly_errors(monkeypatch, service)
        initiated = await service.initiate(InitiateUploadRequest(autoProcess=False, files=[
            {"kind": "video", "originalName": "station.mp4", "mimeType": "video/mp4", "sizeBytes": len(VIDEO)},
            {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf", "sizeBytes": len(PDF)},
        ]))
        upload_id, session_id = initiated["uploadId"], initiated["session"]["id"]
        files = {f["kind"]: f["fileId"] for f in initiated["fileUploads"]}
        await service.put_part(upload_id, files["video"], 1, VIDEO)
        await service.put_part(upload_id, files["caseStudy"], 1, PDF)

        async def marker_deletes_meanwhile(*_a, **_k):
            await container.session_maintenance.delete_session(session_id)

        async def ok(*_a, **_k):
            return None

        monkeypatch.setattr(service, "_validate_committed_video", marker_deletes_meanwhile)
        monkeypatch.setattr(service, "_validate_committed_case_study", ok)
        await service.complete(upload_id, CompleteUploadRequest())
        await service._background_tasks.drain()

        root = container.settings.object_storage_root
        videos = [p for p in root.rglob("*") if p.is_file() and p.suffix == ".mp4"]
        assert videos == []
        assert errors == [], errors
        await container.shutdown()

    asyncio.run(_run())


def test_gcs_delete_during_assembly_leaves_no_video_behind(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        errors = _capture_assembly_errors(monkeypatch, service)
        upload_id, session_id, keys = await _upload_directly(container, bucket)

        async def marker_deletes_meanwhile(*_a, **_k):
            await container.session_maintenance.delete_session(session_id)

        monkeypatch.setattr(service, "_validate_committed_video", marker_deletes_meanwhile)
        await service.complete(upload_id, CompleteUploadRequest())
        await service._background_tasks.drain()

        assert keys["video"] not in bucket.objects
        assert errors == [], errors
        await container.shutdown()

    asyncio.run(_run())


def test_gcs_delete_after_the_case_study_registers_leaves_no_video_behind(tmp_path, monkeypatch) -> None:
    """The delete lands between the asset registration and the commit."""

    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        errors = _capture_assembly_errors(monkeypatch, service)
        upload_id, session_id, keys = await _upload_directly(container, bucket)
        register = service.rubric_assets.register_case_study_storage_ref

        async def register_then_delete(*args, **kwargs):
            result = await register(*args, **kwargs)
            await container.session_maintenance.delete_session(session_id)
            return result

        monkeypatch.setattr(service.rubric_assets, "register_case_study_storage_ref", register_then_delete)
        await service.complete(upload_id, CompleteUploadRequest())
        await service._background_tasks.drain()

        assert keys["video"] not in bucket.objects
        assert keys["caseStudy"] in bucket.objects, "the registered case study is a shared asset"
        assert errors == [], errors
        await container.shutdown()

    asyncio.run(_run())


def test_delete_that_reads_the_session_before_the_commit_leaves_no_video(tmp_path, monkeypatch) -> None:
    """The delete reads the session (no video yet), the assembly then commits
    in full, and only then does the delete remove the row: nothing in the
    assembly sees it go, so the delete must clean up from the row it removed."""

    async def _run() -> None:
        container = create_container(_settings(tmp_path))
        await _init(container)
        service = container.async_uploads

        async def ok(*_a, **_k):
            return None

        monkeypatch.setattr(service, "_validate_committed_video", ok)
        monkeypatch.setattr(service, "_validate_committed_case_study", ok)
        initiated = await service.initiate(InitiateUploadRequest(autoProcess=False, files=[
            {"kind": "video", "originalName": "station.mp4", "mimeType": "video/mp4", "sizeBytes": len(VIDEO)},
            {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf", "sizeBytes": len(PDF)},
        ]))
        upload_id, session_id = initiated["uploadId"], initiated["session"]["id"]
        files = {f["kind"]: f["fileId"] for f in initiated["fileUploads"]}
        await service.put_part(upload_id, files["video"], 1, VIDEO)
        await service.put_part(upload_id, files["caseStudy"], 1, PDF)
        purge = container.jobs.purge_session

        async def purge_after_assembly(sid):
            await service._background_tasks.drain()
            return await purge(sid)

        monkeypatch.setattr(container.jobs, "purge_session", purge_after_assembly)
        await service.complete(upload_id, CompleteUploadRequest())
        await container.session_maintenance.delete_session(session_id)

        root = container.settings.object_storage_root
        assert [p for p in root.rglob("*") if p.is_file() and p.suffix == ".mp4"] == []
        await container.shutdown()

    asyncio.run(_run())


def test_gcs_deleted_assembly_of_a_repeated_pdf_discards_its_own_copy(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        first_id, first_session, first_keys = await _upload_directly(container, bucket)
        await service.complete(first_id, CompleteUploadRequest())
        await _until_settled(container, first_session)

        upload_id, session_id, keys = await _upload_directly(container, bucket)
        register = service.rubric_assets.register_case_study_storage_ref

        async def register_then_delete(*args, **kwargs):
            result = await register(*args, **kwargs)
            await container.session_maintenance.delete_session(session_id)
            return result

        monkeypatch.setattr(service.rubric_assets, "register_case_study_storage_ref", register_then_delete)
        await service.complete(upload_id, CompleteUploadRequest())
        await service._background_tasks.drain()

        assert first_keys["caseStudy"] in bucket.objects
        assert keys["video"] not in bucket.objects
        assert keys["caseStudy"] not in bucket.objects, "the redundant copy is nobody else's"
        await container.shutdown()

    asyncio.run(_run())


# --- S12a: a repeated PDF leaves one object, the shared one -----------------


def test_gcs_repeated_uploads_of_one_pdf_keep_one_object(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        refs = []
        for _ in range(3):
            upload_id, session_id, _keys = await _upload_directly(container, bucket)
            await service.complete(upload_id, CompleteUploadRequest())
            session = await _until_settled(container, session_id)
            await service._background_tasks.drain()
            refs.append(session["files"]["caseStudy"]["storageRef"]["key"])

        assert len(set(refs)) == 1
        assert [key for key in bucket.objects if key.endswith(".pdf")] == [refs[0]]
        await container.shutdown()

    asyncio.run(_run())


def test_gcs_a_repeated_pdf_whose_commit_fails_keeps_its_copy_for_the_retry(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        first_id, first_session, first_keys = await _upload_directly(container, bucket)
        await service.complete(first_id, CompleteUploadRequest())
        await _until_settled(container, first_session)

        upload, keys = await _fail_gcs_commit_after_registration(container, bucket, monkeypatch)
        await service._background_tasks.drain()
        assert keys["caseStudy"] in bucket.objects, "nothing points at the shared one yet"

        await service.complete(str(upload["id"]), CompleteUploadRequest())
        session = await _until_settled(container, str(upload["sessionId"]))
        await service._background_tasks.drain()

        assert session["status"] == "uploaded", session.get("error")
        assert session["files"]["caseStudy"]["storageRef"]["key"] == first_keys["caseStudy"]
        assert [key for key in bucket.objects if key.endswith(".pdf")] == [first_keys["caseStudy"]]
        await container.shutdown()

    asyncio.run(_run())


def test_gcs_a_retry_that_finds_its_own_registration_keeps_the_object(tmp_path, monkeypatch) -> None:
    """The first attempt registered this very object, so the retry is told the
    PDF already exists: the "duplicate" is the registered one."""

    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        service = container.async_uploads
        upload, keys = await _fail_gcs_commit_after_registration(container, bucket, monkeypatch)
        await service._background_tasks.drain()

        await service.complete(str(upload["id"]), CompleteUploadRequest())
        session = await _until_settled(container, str(upload["sessionId"]))
        await service._background_tasks.drain()

        assert session["files"]["caseStudy"]["rubricDeduplicated"] is True
        assert session["files"]["caseStudy"]["storageRef"]["key"] == keys["caseStudy"]
        assert keys["caseStudy"] in bucket.objects
        await container.shutdown()

    asyncio.run(_run())


# --- Deleting before the commit: the delete discards the upload itself ------


def test_gcs_deleting_before_complete_leaves_no_video_behind(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        _upload_id, session_id, keys = await _upload_directly(container, bucket)

        await container.session_maintenance.delete_session(session_id)

        assert keys["video"] not in bucket.objects
        assert keys["caseStudy"] not in bucket.objects
        await container.shutdown()

    asyncio.run(_run())


def test_gcs_deleting_a_failed_upload_keeps_only_the_registered_case_study(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init_gcs(container)
        upload, keys = await _fail_gcs_commit_after_registration(container, bucket, monkeypatch)
        await container.async_uploads._background_tasks.drain()

        await container.session_maintenance.delete_session(str(upload["sessionId"]))

        assert keys["video"] not in bucket.objects
        assert keys["caseStudy"] in bucket.objects
        await container.shutdown()

    asyncio.run(_run())


# --- Deleting while the server is importing from Google Drive ---------------


def _delete_during_stream(container, drive, session_id: str, *, after_bytes: int) -> None:
    original = drive.stream

    async def stream(file_id, *, access_token=None, offset=0):
        sent, deleted = 0, False
        async for chunk in original(file_id, access_token=access_token, offset=offset):
            yield chunk
            sent += len(chunk)
            if sent > after_bytes and not deleted:
                deleted = True
                await container.session_maintenance.delete_session(session_id)

    drive.stream = stream


def test_deleting_during_a_drive_import_leaves_no_parts(tmp_path) -> None:
    drive = FakeDrive({FILE_ID: _drive_video()})
    client, _ = _client(tmp_path, drive)
    container = client.app.state.container
    service = container.async_uploads

    async def _run() -> None:
        upload_id, file_id, session_id = await _initiate(container)
        _delete_during_stream(container, drive, session_id, after_bytes=MB)
        await service.start_import(upload_id, file_id, _drive_request())
        await service.drain_imports()

    asyncio.run(_run())

    staging = container.settings.object_storage_staging_root
    assert [p for p in staging.rglob("*") if p.is_file()] == []


def test_gcs_deleting_during_a_drive_import_leaves_no_object(tmp_path, monkeypatch) -> None:
    container, bucket = _gcs_with_writable_blobs(tmp_path, monkeypatch)

    async def _run() -> None:
        await _init(container)
        initiated = await container.async_uploads.initiate(InitiateUploadRequest(autoProcess=False, files=[
            {"kind": "video", "originalName": "station-3.mp4", "mimeType": "video/mp4", "sizeBytes": len(DRIVE_VIDEO)},
            {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf", "sizeBytes": len(PDF)},
        ]))
        upload_id, session_id = initiated["uploadId"], initiated["session"]["id"]
        video = next(item for item in initiated["fileUploads"] if item["kind"] == "video")
        # Late enough that the object is finalised after the session is gone.
        _delete_during_stream(container, container.async_uploads.drive, session_id, after_bytes=len(DRIVE_VIDEO) - 1)
        await container.async_uploads.start_import(upload_id, video["fileId"], _drive_request())
        await container.async_uploads.drain_imports()
        assert video["key"] not in bucket.objects

    asyncio.run(_run())
