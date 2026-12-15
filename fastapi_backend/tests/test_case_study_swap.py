"""Swapping a session's case study before it is marked.

The service and its route (through the real route table), the two storage
backends' ``store_object``, and the clip path's reading of the swapped file.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app.domain.case_study import case_study_for_child, ensure_case_study_replaceable
from app.core.exceptions import AppError
from app.services.container import create_container
from app.storage import GcsObjectStorageService, LocalObjectStorageService
from tests.test_clip_assess_idempotent import _build, _children
from tests.test_gcs_upload_lifecycle import FakeBlob, FakeBucket
from tests.test_routes import build_test_client
from tests.test_session_maintenance import _settings

OLD_PDF = b"%PDF-1.4 old case study"
NEW_PDF = b"%PDF-1.4 new case study"


def _auth(client) -> dict[str, str]:
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _seed(client, session_id: str = "s1", **overrides: Any) -> Path:
    """A cropped long recording whose case study is a committed local object."""
    container = client.app.state.container
    old_path = container.settings.object_storage_root / "sessions" / session_id / "source" / "caseStudy" / "old.pdf"
    old_path.parent.mkdir(parents=True, exist_ok=True)
    old_path.write_bytes(OLD_PDF)
    session = {
        "id": session_id,
        "name": f"Long {session_id}",
        "createdAt": "2026-01-01T00:00:00Z",
        "status": "cropped",
        "workflow": "long",
        "files": {
            "caseStudy": {
                "originalName": "old.pdf",
                "absolutePath": str(old_path),
                "storageRef": {"provider": "local", "key": f"sessions/{session_id}/source/caseStudy/old.pdf"},
            }
        },
        "outputs": {"videoClips": []},
        **overrides,
    }
    asyncio.run(container.sessions.write(session))
    return old_path


def _put(client, session_id: str, content: bytes = NEW_PDF, name: str = "new.pdf", mime: str = "application/pdf"):
    return client.put(
        f"/api/sessions/{session_id}/case-study",
        headers=_auth(client),
        files={"caseStudy": (name, content, mime)},
    )


def test_swap_stores_a_new_object_and_leaves_the_old_one(tmp_path) -> None:
    client = build_test_client(tmp_path)
    old_path = _seed(client)

    response = _put(client, "s1")

    assert response.status_code == 200, response.text
    meta = response.json()["session"]["files"]["caseStudy"]
    assert meta["originalName"] == "new.pdf"
    assert meta["replacedAt"]
    assert meta["storageRef"]["key"] != "sessions/s1/source/caseStudy/old.pdf"
    assert re.match(r"^sessions/s1/source/caseStudy/[0-9a-f]{12}/new\.pdf$", meta["storageRef"]["key"])
    stored = asyncio.run(client.app.state.container.sessions.read("s1"))
    assert Path(stored["files"]["caseStudy"]["absolutePath"]).read_bytes() == NEW_PDF
    assert old_path.read_bytes() == OLD_PDF, "the old object may be shared and must not be touched"
    asset = asyncio.run(client.app.state.container.rubric_assets.repository.read(meta["rubricAssetId"]))
    assert asset["rubricType"] == "case_study"
    # The write is durable, not just echoed.
    assert stored["files"]["caseStudy"]["rubricAssetId"] == meta["rubricAssetId"]
    # Nothing is left in staging.
    staging = client.app.state.container.settings.object_storage_staging_root / "case-study-swaps"
    assert not list(staging.glob("*"))


def test_swapping_in_a_pdf_that_is_already_an_asset_reuses_it(tmp_path) -> None:
    client = build_test_client(tmp_path)
    _seed(client, "s1")
    _seed(client, "s2")
    first = _put(client, "s1").json()["session"]["files"]["caseStudy"]

    second = _put(client, "s2").json()["session"]["files"]["caseStudy"]

    assert second["rubricAssetId"] == first["rubricAssetId"]
    assert second["rubricDeduplicated"] is True
    assert second["storageRef"]["key"] == first["storageRef"]["key"]
    stored = asyncio.run(client.app.state.container.sessions.read("s2"))
    assert Path(stored["files"]["caseStudy"]["absolutePath"]).read_bytes() == NEW_PDF


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"parentSessionId": "s0"}, "recording it was cut from"),
        ({"status": "processing"}, "being processed"),
        ({"outputs": {"scores": {"file": "x"}}}, "already been marked"),
    ],
)
def test_refusals_by_session_state(tmp_path, overrides, message) -> None:
    client = build_test_client(tmp_path)
    old_path = _seed(client, **overrides)

    response = _put(client, "s1")

    assert response.status_code == 409
    assert message in response.json()["detail"]
    assert old_path.read_bytes() == OLD_PDF
    stored = asyncio.run(client.app.state.container.sessions.read("s1"))
    assert "replacedAt" not in stored["files"]["caseStudy"]


def test_an_export_job_occupying_the_session_refuses_the_swap(tmp_path) -> None:
    client = build_test_client(tmp_path)
    _seed(client)
    asyncio.run(client.app.state.container.jobs.enqueue("s1", "export_clips", {}, auto_start=False))

    assert _put(client, "s1").status_code == 409


def test_unknown_session_is_404(tmp_path) -> None:
    client = build_test_client(tmp_path)
    assert _put(client, "nope").status_code == 404


def test_a_missing_file_is_400(tmp_path) -> None:
    client = build_test_client(tmp_path)
    _seed(client)
    response = client.put("/api/sessions/s1/case-study", headers=_auth(client), data={"x": "y"})
    assert response.status_code == 400


def test_a_file_that_is_not_a_pdf_is_400(tmp_path) -> None:
    client = build_test_client(tmp_path)
    _seed(client)
    assert _put(client, "s1", name="notes.txt", mime="text/plain").status_code == 400
    # Named like a PDF, bytes of something else.
    assert _put(client, "s1", content=b"just words").status_code == 400
    stored = asyncio.run(client.app.state.container.sessions.read("s1"))
    assert "replacedAt" not in stored["files"]["caseStudy"]


def test_a_file_over_the_pdf_limit_is_413(tmp_path) -> None:
    client = build_test_client(tmp_path, max_pdf_upload_mb=1)
    _seed(client)
    response = _put(client, "s1", content=b"%PDF-" + b"x" * (1024 * 1024))
    assert response.status_code == 413
    staging = client.app.state.container.settings.object_storage_staging_root / "case-study-swaps"
    assert not list(staging.glob("*"))


def test_the_eligibility_rule_is_one_function() -> None:
    ensure_case_study_replaceable({"status": "uploaded", "outputs": {"scores": None}})
    with pytest.raises(AppError):
        ensure_case_study_replaceable({"status": "queued"})


# --- clips read the swapped case study -------------------------------------


def _swap_parent_case_study(store, tmp_path: Path) -> Path:
    new_pdf = tmp_path / "swapped.pdf"
    new_pdf.write_bytes(NEW_PDF)
    store.sessions["parent-1"]["files"]["caseStudy"] = {
        "originalName": "swapped.pdf",
        "fileName": "swapped.pdf",
        "absolutePath": str(new_pdf),
        "rubricAssetId": "asset-2",
        "contentSha256": "abc",
    }
    return new_pdf


def test_a_clip_assessed_after_the_swap_carries_the_new_case_study(tmp_path) -> None:
    service, store, _jobs, _maintenance, tmp = _build(tmp_path)
    new_pdf = _swap_parent_case_study(store, tmp)

    asyncio.run(service.assess_clip("parent-1", "clip-a"))

    child = _children(store)[0]
    assert child["files"]["caseStudy"] == case_study_for_child(store.sessions["parent-1"]["files"]["caseStudy"])
    assert child["files"]["caseStudy"]["absolutePath"] == str(new_pdf)


def test_re_assessing_a_finished_child_adopts_the_swapped_case_study(tmp_path) -> None:
    service, store, _jobs, _maintenance, tmp = _build(tmp_path)
    asyncio.run(service.assess_clip("parent-1", "clip-a"))
    child_id = _children(store)[0]["id"]
    store.sessions[child_id]["status"] = "completed"
    new_pdf = _swap_parent_case_study(store, tmp)

    asyncio.run(service.assess_clip("parent-1", "clip-a"))

    adopted = store.sessions[child_id]["files"]["caseStudy"]
    assert adopted["absolutePath"] == str(new_pdf)
    assert adopted["rubricAssetId"] == "asset-2"


# --- storage backends -------------------------------------------------------


def test_local_store_object_mints_a_new_key_each_call(tmp_path) -> None:
    settings = _settings(tmp_path)
    storage = LocalObjectStorageService(settings)

    async def _store(name: str) -> dict:
        source = tmp_path / name
        source.write_bytes(NEW_PDF)
        ref = await storage.store_object(
            session_id="s1", kind="caseStudy", safe_name="case.pdf", source_path=source, mime_type="application/pdf"
        )
        assert not source.exists(), "the source is consumed"
        return ref

    first = asyncio.run(_store("a.pdf"))
    second = asyncio.run(_store("b.pdf"))

    assert first["key"] != second["key"]
    assert first["provider"] == "local"
    assert first["sizeBytes"] == len(NEW_PDF)
    assert Path(first["localPath"]) == settings.object_storage_root / first["key"]
    assert Path(first["localPath"]).read_bytes() == NEW_PDF
    assert asyncio.run(storage.materialize(first)) == Path(first["localPath"])


class _UploadingBlob(FakeBlob):
    def upload_from_filename(self, filename, content_type=None, if_generation_match=None) -> None:
        assert if_generation_match == 0, "a replacement must never overwrite an object"
        assert self.name not in self.bucket.objects
        self.data = Path(filename).read_bytes()
        self.content_type = content_type
        FakeBlob._next_generation += 1
        self.generation = FakeBlob._next_generation
        self.bucket.objects[self.name] = self


class _UploadingBucket(FakeBucket):
    def blob(self, name: str) -> FakeBlob:
        return self.objects.get(name) or _UploadingBlob(self, name)


def test_gcs_store_object_uploads_a_new_blob_and_caches_the_file(tmp_path) -> None:
    settings = replace(_settings(tmp_path), storage_backend="gcs", gcs_bucket="osce-test",
                       gcs_cache_root_override=str(tmp_path / "gcs-cache"))
    storage = GcsObjectStorageService(settings)
    bucket = _UploadingBucket()
    storage._bucket = bucket
    source = tmp_path / "case.pdf"
    source.write_bytes(NEW_PDF)

    ref = asyncio.run(
        storage.store_object(
            session_id="s1", kind="caseStudy", safe_name="case.pdf", source_path=source, mime_type="application/pdf"
        )
    )

    assert ref["provider"] == "gcs" and ref["bucket"] == "osce-test"
    assert bucket.objects[ref["key"]].data == NEW_PDF
    assert ref["generation"]
    assert Path(ref["localPath"]).read_bytes() == NEW_PDF
    assert not source.exists()
    # materialize finds the cached copy without a download.
    bucket.objects.clear()
    assert asyncio.run(storage.materialize(ref)) == Path(ref["localPath"])
