"""A relayed upload commits only when every part of its plan arrived.

``initiate`` hands the browser a part size, and part N is bytes
``[(N-1) * partSize, N * partSize)`` of the file: assembly concatenates the
parts in number order. Completeness used to be judged by the sum of the part
sizes alone, so a ledger with a hole whose other parts happened to add up to
the declared size was committed, and the stored video was the wrong bytes.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.exceptions import AppError
from app.database.orm import OrmDatabase
from app.repositories.session_repository import SessionRepository
from app.repositories.upload_repository import UploadRepository
from app.services.async_upload_service import AsyncUploadService
from app.services.event_service import EventService
from app.services.session_service import SessionService
from app.storage import LocalObjectStorageService
from tests.test_routes import build_test_client

MB = 1024 * 1024
CASE_STUDY = b"%PDF-1.4 case"


def _signed_in(tmp_path: Path) -> tuple[TestClient, dict[str, str]]:
    client = build_test_client(tmp_path, upload_part_size_mb=1)
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    return client, {"Authorization": f"Bearer {token}"}


def _initiate(client: TestClient, headers: dict[str, str], video_size: int) -> tuple[str, dict, dict]:
    response = client.post(
        "/api/uploads/initiate",
        headers=headers,
        json={
            "workflow": "standard",
            "autoProcess": False,
            "files": [
                {"kind": "video", "originalName": "station.mp4", "mimeType": "video/mp4", "sizeBytes": video_size},
                {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf", "sizeBytes": len(CASE_STUDY)},
            ],
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    video = next(item for item in body["fileUploads"] if item["kind"] == "video")
    case_study = next(item for item in body["fileUploads"] if item["kind"] == "caseStudy")
    assert video["partSizeBytes"] == MB
    return body["uploadId"], video, case_study


def _put(client: TestClient, headers: dict[str, str], upload_id: str, plan: dict, part_number: int, body: bytes):
    return client.put(
        f"/api/uploads/{upload_id}/parts/{part_number}?fileId={plan['fileId']}",
        headers=headers,
        content=body,
    )


def test_a_part_that_does_not_fit_the_plan_is_refused(tmp_path) -> None:
    """Part 3 of a 2 MB + 10 B file is the last 10 bytes; it cannot be 1 MB,
    and there is no part 4. Neither may land in the ledger."""
    client, headers = _signed_in(tmp_path)
    upload_id, video, _ = _initiate(client, headers, video_size=2 * MB + 10)

    too_long = _put(client, headers, upload_id, video, 3, b"C" * MB)
    beyond = _put(client, headers, upload_id, video, 4, b"D" * 10)
    too_short = _put(client, headers, upload_id, video, 1, b"A" * 10)

    assert too_long.status_code == 400, too_long.text
    assert beyond.status_code == 413, beyond.text
    assert too_short.status_code == 400, too_short.text
    status = client.get(f"/api/uploads/{upload_id}", headers=headers).json()["upload"]
    recorded = next(item for item in status["files"] if item["fileId"] == video["fileId"])
    assert recorded["parts"] == []
    assert recorded["uploadedBytes"] == 0


def test_an_upload_whose_part_2_never_arrived_cannot_be_completed(tmp_path) -> None:
    """The audit's repro over HTTP: parts 1, 3 and 4 add up to the declared
    size, part 2 never arrived. ``complete`` must refuse rather than assemble
    A…AC…CD…D as the student's video."""
    client, headers = _signed_in(tmp_path)
    upload_id, video, case_study = _initiate(client, headers, video_size=2 * MB + 10)

    # Whether parts 3 and 4 are refused on arrival or only at ``complete``,
    # the outcome that matters is the same: nothing is committed.
    _put(client, headers, upload_id, video, 1, b"A" * MB)
    _put(client, headers, upload_id, video, 3, b"C" * MB)
    _put(client, headers, upload_id, video, 4, b"D" * 10)
    _put(client, headers, upload_id, case_study, 1, CASE_STUDY)

    complete = client.post(f"/api/uploads/{upload_id}/complete", headers=headers, json={})

    assert complete.status_code == 400, complete.text
    assert "incomplete" in complete.text
    container = client.app.state.container
    upload = asyncio.run(container.async_uploads.repository.read(upload_id))
    assert upload["status"] not in {"assembling", "committed"}
    session = asyncio.run(container.sessions.read(str(upload["sessionId"])))
    assert session["status"] == "waiting_for_upload"


def test_parts_sent_out_of_order_assemble_in_plan_order(tmp_path) -> None:
    """The browser sends parts concurrently, so they land in any order; the
    committed file is still the file, byte for byte."""
    client, headers = _signed_in(tmp_path)
    original = b"A" * MB + b"B" * MB + b"C" * 10
    upload_id, video, case_study = _initiate(client, headers, video_size=len(original))

    for part_number in (3, 1, 2):
        start = (part_number - 1) * MB
        response = _put(client, headers, upload_id, video, part_number, original[start : start + MB])
        assert response.status_code == 200, response.text
    assert _put(client, headers, upload_id, case_study, 1, CASE_STUDY).status_code == 200

    complete = client.post(f"/api/uploads/{upload_id}/complete", headers=headers, json={})
    assert complete.status_code == 202, complete.text

    container = client.app.state.container

    async def no_probe(_path: Any) -> float:
        return 1.0

    container.media.get_video_duration_seconds = no_probe
    asyncio.run(container.async_uploads._assemble_and_dispatch(upload_id, False))

    upload = asyncio.run(container.async_uploads.repository.read(upload_id))
    assert upload["status"] == "committed", upload.get("error")
    session = asyncio.run(container.sessions.read(str(upload["sessionId"])))
    assert Path(session["files"]["video"]["absolutePath"]).read_bytes() == original


def test_restart_recovery_does_not_resume_an_assembly_with_a_missing_part(tmp_path) -> None:
    """An upload a pre-fix server admitted to ``assembling`` with a hole in its
    ledger, interrupted by the very restart that deploys the fix: recovery must
    fail it, not resume the assembly that would commit the wrong bytes."""
    settings = Settings(root_dir=tmp_path, backend_root=tmp_path)
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir()
    database = OrmDatabase(tmp_path / "s.sqlite3")
    upload_repo = UploadRepository(database, uploads_dir)
    sessions = SessionRepository(database)
    resumed: list[str] = []

    class ResumeProbe(AsyncUploadService):
        async def _assemble_and_dispatch(self, upload_id: str, should_process: bool) -> None:  # type: ignore[override]
            resumed.append(upload_id)

    service = ResumeProbe(
        settings,
        upload_repo,
        SessionService(settings, sessions),
        storage=LocalObjectStorageService(settings),
        jobs=None,  # type: ignore[arg-type]
        media=None,  # type: ignore[arg-type]
        events=EventService(settings),
        rubric_assets=None,  # type: ignore[arg-type]
        videos=None,  # type: ignore[arg-type]
    )

    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        await sessions.write({"id": "s1", "name": "Case", "status": "assembling", "createdAt": "2026-01-01T00:00:00Z"})
        await upload_repo.write(
            {
                "id": "u1",
                "sessionId": "s1",
                "status": "assembling",
                "expiresAt": "2099-01-01T00:00:00Z",
                "autoProcess": True,
                "files": [
                    {
                        "fileId": "f1",
                        "kind": "video",
                        "sizeBytes": 12,
                        "partSizeBytes": 4,
                        "parts": [
                            {"partNumber": 1, "sizeBytes": 4},
                            {"partNumber": 3, "sizeBytes": 8},
                        ],
                    }
                ],
            }
        )
        await service.recover_stale_assembling_uploads()
        await asyncio.sleep(0)
        return await upload_repo.read("u1"), await sessions.read("s1")

    upload, session = asyncio.run(scenario())
    assert resumed == []
    assert upload["status"] == "failed"
    assert session["status"] == "failed"


def test_a_ledger_with_a_hole_is_never_complete(tmp_path) -> None:
    """The storage contract itself, for a ledger built before parts were held
    to their slots: parts 1 and 3 add up to the declared 12 bytes around a
    missing part 2. Neither the pre-commit check nor the assembly accepts it,
    and no object is written."""
    settings = Settings(root_dir=tmp_path, backend_root=tmp_path)
    storage = LocalObjectStorageService(settings)
    file_record = {
        "fileId": "f1",
        "kind": "video",
        "key": "sessions/s1/source/video/v.mp4",
        "sizeBytes": 12,
        "partSizeBytes": 4,
        "status": "uploading",
        "parts": [
            {"partNumber": 1, "sizeBytes": 4},
            {"partNumber": 3, "sizeBytes": 8},
        ],
    }
    upload = {"id": "u1", "status": "uploading", "files": [file_record]}

    with pytest.raises(AppError) as before_commit:
        asyncio.run(storage.verify_received(upload, file_record))
    with pytest.raises(AppError) as at_assembly:
        asyncio.run(storage.complete_file(upload, file_record))

    assert before_commit.value.status_code == 400
    assert at_assembly.value.status_code == 400
    assert not (settings.object_storage_root / file_record["key"]).exists()
