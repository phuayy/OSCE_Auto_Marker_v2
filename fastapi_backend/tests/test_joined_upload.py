"""Several recordings uploaded as one session (the front half of "stitch").

The upload commits every part as its own object and queues ONE
``stitch_recording`` job; the join itself is another package's job. These tests
push real parts through the local backend and the real routes. ``stitch_recording``
has no executor registered by this package, so ``start_job`` is stubbed wherever a
test lets assembly dispatch.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import update

from app.core.exceptions import AppError
from app.core.rate_limit import FixedWindowRateLimiter
from app.database.models import SessionRecord
from app.domain.actors import Actor
from app.domain.enums import TaskType, UploadStatus
from app.domain.stitching import MAX_STITCH_PARTS
from app.domain.users import UserRole, UserStatus
from app.schemas.uploads import CompleteUploadRequest, InitiateUploadRequest
from app.services.container import create_container
from tests.fixtures.local_upload import PDF, committed_files, settled, stub_ffprobe
from tests.test_gcs_upload_lifecycle import _gcs_container
from tests.test_routes import build_test_client
from tests.test_session_maintenance import _init, _settings, _settings_with_retention

PARTS = [b"a" * 40, b"b" * 25, b"c" * 33]


def _video(name: str, size: int = 10) -> dict:
    return {"kind": "video", "originalName": name, "mimeType": "video/mp4", "sizeBytes": size}


CASE = {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf", "sizeBytes": len(PDF)}


def _request(videos: int, **extra) -> InitiateUploadRequest:
    return InitiateUploadRequest(files=[*(_video(f"p{n}.mp4") for n in range(videos)), CASE], **extra)


# --- schema ---------------------------------------------------------------------


@pytest.mark.parametrize("videos", [1, 2, MAX_STITCH_PARTS])
def test_one_to_the_maximum_videos_are_accepted(videos) -> None:
    assert len(_request(videos).files) == videos + 1


@pytest.mark.parametrize(
    "files, message",
    [
        ([CASE], "At least one video"),
        ([*(_video(f"p{n}.mp4") for n in range(MAX_STITCH_PARTS + 1)), CASE], f"At most {MAX_STITCH_PARTS}"),
        ([_video("a.mp4"), CASE, CASE], "Exactly one caseStudy"),
        ([_video("a.mp4"), _video("b.mp4")], "Exactly one caseStudy"),
    ],
)
def test_other_file_mixes_are_refused_with_a_clear_message(files, message) -> None:
    with pytest.raises(ValidationError, match=message):
        InitiateUploadRequest(files=files)


# --- initiate -------------------------------------------------------------------


async def _container(tmp_path):
    container = create_container(_settings(tmp_path))
    await _init(container)
    stub_ffprobe(container)

    async def no_dispatch(_job):
        return None

    container.jobs.start_job = no_dispatch  # stitch_recording has no executor here
    return container


async def _joined_upload(container, *, bodies=PARTS, case: bytes = PDF, names=None, **extra) -> tuple[str, str]:
    names = names or [f"part{n + 1}.mp4" for n in range(len(bodies))]
    initiated = await container.async_uploads.initiate(
        InitiateUploadRequest(
            files=[
                *(_video(name, len(body)) for name, body in zip(names, bodies)),
                {**CASE, "sizeBytes": len(case)},
            ],
            **extra,
        )
    )
    upload = await container.async_uploads.repository.read(initiated["uploadId"])
    for record, body in zip(upload["files"], [*bodies, case]):
        await container.async_uploads.put_part(upload["id"], record["fileId"], 1, body)
    return initiated["uploadId"], initiated["session"]["id"]


def test_initiate_records_pending_parts_in_order_and_one_stitch_job(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        initiated = await container.async_uploads.initiate(_request(3))
        session = await container.sessions.read(initiated["session"]["id"])

        assert session["files"]["video"] is None
        assert [p["originalName"] for p in session["files"]["videoParts"]] == ["p0.mp4", "p1.mp4", "p2.mp4"]
        assert all(p["uploadStatus"] == UploadStatus.INITIATED for p in session["files"]["videoParts"])
        assert initiated["job"]["taskType"] == TaskType.STITCH_RECORDING
        assert [f["kind"] for f in initiated["fileUploads"]] == ["video", "video", "video", "caseStudy"]
        assert [f["originalName"] for f in initiated["fileUploads"][:3]] == ["p0.mp4", "p1.mp4", "p2.mp4"]
        await container.shutdown()

    asyncio.run(_run())


def test_one_video_is_unchanged(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        initiated = await container.async_uploads.initiate(_request(1))
        session = await container.sessions.read(initiated["session"]["id"])
        assert "videoParts" not in session["files"]
        assert session["files"]["video"]["originalName"] == "p0.mp4"
        assert initiated["job"]["taskType"] == TaskType.PROCESS_SESSION
        await container.shutdown()

    asyncio.run(_run())


SAME_STORED_NAMES = [
    ("GX01.MP4", "GX01.MP4", "gx01.mp4"),  # two memory cards; one name on Windows
    ("Station 1.mp4", "Station-1.mp4", "Station (1).mp4"),
    ("学生一.mp4", "学生二.mp4", "é.mp4"),  # nothing survives sanitising
    ("a" * 72 + "-1.mp4", "a" * 72 + "-2.mp4", "a" * 72 + "-3.mp4"),
]


@pytest.mark.parametrize("names", SAME_STORED_NAMES, ids=["case", "punctuation", "non-ascii", "long"])
def test_parts_whose_names_would_collide_are_each_kept(tmp_path, names) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        upload_id, session_id = await _joined_upload(container, names=names)
        await container.async_uploads.complete(upload_id, CompleteUploadRequest())
        session = await settled(container, session_id)

        parts = session["files"]["videoParts"]
        # Each recording kept its own bytes, in order, and its own name.
        assert [Path(p["storageRef"]["localPath"]).read_bytes() for p in parts] == PARTS
        assert [p["originalName"] for p in parts] == list(names)
        assert len({p["storageRef"]["key"].casefold() for p in parts}) == 3
        await container.shutdown()

    asyncio.run(_run())


def test_gcs_parts_whose_names_would_collide_are_each_kept(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container, bucket = _gcs_container(tmp_path, monkeypatch)
        await _init(container)

        async def no_dispatch(_job):
            return None

        container.jobs.start_job = no_dispatch
        initiated = await container.async_uploads.initiate(
            InitiateUploadRequest(files=[*(_video("GX01.MP4", len(body)) for body in PARTS), CASE])
        )
        for plan, body in zip(initiated["fileUploads"], [*PARTS, PDF]):
            assert bucket.receive_direct_upload(plan["key"], body, plan["mimeType"])
        await container.async_uploads.complete(initiated["uploadId"], CompleteUploadRequest())
        session = await settled(container, initiated["session"]["id"])

        assert session["status"] == "queued", session.get("error")
        refs = [p["storageRef"] for p in session["files"]["videoParts"]]
        assert [bucket.objects[ref["key"]].data for ref in refs] == PARTS
        assert [Path(ref["localPath"]).read_bytes() for ref in refs] == PARTS
        await container.shutdown()

    asyncio.run(_run())


def test_an_upload_reserved_under_plain_part_names_still_completes(tmp_path) -> None:
    """Keys are minted once, at initiate: a transfer that straddles the update
    keeps the ones its record holds."""

    async def _run() -> None:
        container = await _container(tmp_path)
        upload_id, session_id = await _joined_upload(container)
        upload = await container.async_uploads.repository.read(upload_id)
        for record in upload["files"][:3]:
            record["key"] = f"sessions/{session_id}/source/video/{record['safeName']}"
        await container.async_uploads.repository.write(upload)

        await container.async_uploads.complete(upload_id, CompleteUploadRequest())
        session = await settled(container, session_id)
        parts = session["files"]["videoParts"]
        assert [Path(p["storageRef"]["localPath"]).name for p in parts] == ["part1.mp4", "part2.mp4", "part3.mp4"]
        await container.session_maintenance.delete_session(session_id)
        assert [p.name for p in committed_files(container)] == ["case.pdf"]
        await container.shutdown()

    asyncio.run(_run())


def test_part_progress_is_mirrored_onto_the_session(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        upload_id, session_id = await _joined_upload(container)
        session = await container.sessions.read(session_id)
        parts = session["files"]["videoParts"]
        assert [p["uploadedBytes"] for p in parts] == [len(b) for b in PARTS]
        assert session["files"]["video"] is None
        await container.shutdown()

    asyncio.run(_run())


# --- assembly -------------------------------------------------------------------


def test_assembly_commits_every_part_and_queues_one_stitch_job(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        upload_id, session_id = await _joined_upload(container, autoProcess=False)
        await container.async_uploads.complete(upload_id, CompleteUploadRequest())
        session = await settled(container, session_id)

        assert session["status"] == "queued"
        assert session["files"]["video"] is None
        parts = session["files"]["videoParts"]
        assert [p["originalName"] for p in parts] == ["part1.mp4", "part2.mp4", "part3.mp4"]
        assert [p["sizeBytes"] for p in parts] == [len(b) for b in PARTS]
        assert all(p["storageRef"]["localPath"] for p in parts)
        assert session["job"]["taskType"] == TaskType.STITCH_RECORDING

        jobs = await container.jobs.repository.list_for_session(session_id)
        assert [j["taskType"] for j in jobs] == [TaskType.STITCH_RECORDING]
        assert jobs[0]["payload"] == {"uploadId": upload_id, "workflow": "standard", "autoProcess": False}
        assert session["upload"]["status"] == UploadStatus.COMMITTED
        assert len(committed_files(container)) == 4  # three parts and the case study
        await container.shutdown()

    asyncio.run(_run())


def test_a_bad_part_fails_the_upload_and_discards_every_committed_part(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        calls = []

        async def duration(path):
            calls.append(path)
            if len(calls) == 2:
                raise RuntimeError("ffprobe could not parse the file")
            return 5.0

        container.media.get_video_duration_seconds = duration
        upload_id, session_id = await _joined_upload(container)
        await container.async_uploads.complete(upload_id, CompleteUploadRequest())
        session = await settled(container, session_id)

        assert session["status"] == "failed"
        assert "could not be read" in session["error"]
        assert committed_files(container) == []
        await container.shutdown()

    asyncio.run(_run())


def test_a_joined_assembly_resumes_after_a_restart(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        upload_id, session_id = await _joined_upload(container)
        repo = container.async_uploads.repository
        upload = await repo.read(upload_id)
        upload["status"] = UploadStatus.ASSEMBLING
        upload["autoProcess"] = True
        await repo.write(upload)

        await container.async_uploads.recover_stale_assembling_uploads()
        session = await settled(container, session_id)
        assert session["status"] == "queued"
        assert len(session["files"]["videoParts"]) == 3
        await container.shutdown()

    asyncio.run(_run())


def test_recovery_fails_a_joined_assembly_with_one_part_missing(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        initiated = await container.async_uploads.initiate(_request(3))
        upload = await container.async_uploads.repository.read(initiated["uploadId"])
        for record in upload["files"][:2]:  # the third video never arrived
            await container.async_uploads.put_part(upload["id"], record["fileId"], 1, b"x" * 10)
        upload = await container.async_uploads.repository.read(initiated["uploadId"])
        upload["status"] = UploadStatus.ASSEMBLING
        await container.async_uploads.repository.write(upload)

        await container.async_uploads.recover_stale_assembling_uploads()
        assert (await container.async_uploads.repository.read(upload["id"]))["status"] == UploadStatus.FAILED
        await container.shutdown()

    asyncio.run(_run())


def test_abort_clears_every_part(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        upload_id, session_id = await _joined_upload(container)
        staging = container.settings.object_storage_staging_root / upload_id
        assert staging.exists()
        await container.async_uploads.abort(upload_id)
        assert not staging.exists()
        assert (await container.sessions.read(session_id))["status"] == "cancelled"
        await container.shutdown()

    asyncio.run(_run())


def test_expiry_reclaims_every_part_and_cancels_the_stitch_job(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        upload_id, session_id = await _joined_upload(container)
        repo = container.async_uploads.repository
        upload = await repo.read(upload_id)
        upload["expiresAt"] = "2000-01-01T00:00:00Z"
        await repo.write(upload)

        await container.async_uploads.recover_expired_uploads()
        assert not (container.settings.object_storage_staging_root / upload_id).exists()
        assert (await container.sessions.read(session_id))["status"] == "failed"
        job = (await container.jobs.repository.list_for_session(session_id))[0]
        assert job["taskType"] == TaskType.STITCH_RECORDING and job["status"] == "cancelled"
        await container.shutdown()

    asyncio.run(_run())


# --- admission ------------------------------------------------------------------


def test_a_joined_upload_is_one_upload_against_the_concurrency_cap(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        user = await container.users.create(
            username="u1", email=None, display_name="u1", role=UserRole.MARKER, status=UserStatus.ACTIVE,
            password_hash=None,
        )
        actor = Actor(user_id=user.id, username="u1")
        await container.async_uploads.initiate(_request(MAX_STITCH_PARTS), actor=actor)
        async with container.async_uploads.repository.admission(user.id) as active:
            assert active == 1
        await container.shutdown()

    asyncio.run(_run())


def test_a_joined_upload_spends_one_expensive_operation_unit(tmp_path) -> None:
    client = build_test_client(tmp_path)
    client.app.state.container.expensive_operation_rate_limiter = FixedWindowRateLimiter(
        max_attempts=1, window_seconds=3600
    )
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    body = {"files": [*(_video(f"{n}.mp4") for n in range(5)), CASE]}
    assert client.post("/api/uploads/initiate", headers=headers, json=body).status_code == 201
    assert client.post("/api/uploads/initiate", headers=headers, json=body).status_code == 429


# --- session maintenance ---------------------------------------------------------


def test_rerun_of_an_unjoined_session_is_the_stitch_job(tmp_path) -> None:
    from app.services.session_maintenance_service import SessionMaintenanceService

    pending = {"files": {"video": None, "videoParts": [{"originalName": "a.mp4"}]}, "workflow": "long"}
    assert SessionMaintenanceService._task_type_for(pending) == TaskType.STITCH_RECORDING
    joined = {"files": {"video": {"absolutePath": "/x.mp4"}}, "workflow": "standard"}
    assert SessionMaintenanceService._task_type_for(joined) == TaskType.PROCESS_SESSION


def test_deleting_a_joined_session_removes_every_part_object(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        upload_id, session_id = await _joined_upload(container)
        await container.async_uploads.complete(upload_id, CompleteUploadRequest())
        await settled(container, session_id)
        assert len(committed_files(container)) == 4

        await container.session_maintenance.delete_session(session_id)
        # The case study is a shared rubric asset and stays.
        assert [p.name for p in committed_files(container)] == ["case.pdf"]
        await container.shutdown()

    asyncio.run(_run())


async def _failed_join(container) -> str:
    """An assembled joined upload whose stitch job then failed for good."""
    upload_id, session_id = await _joined_upload(container)
    await container.async_uploads.complete(upload_id, CompleteUploadRequest())
    await settled(container, session_id)
    (stitch,) = await container.jobs.repository.list_for_session(session_id)
    claim = await container.jobs.repository.claim_queued(stitch["id"], "w1")
    await container.jobs.repository.mark_failed(stitch["id"], "Part 2 is not a video.", lease=claim.lease)

    def fail(current):
        current["status"] = "failed"
        current["error"] = "Part 2 is not a video."

    await container.sessions.update(session_id, fail)
    return session_id


async def _age(container, session_id: str) -> None:
    async with container.orm_database.unit_of_work() as db:
        await db.execute(
            update(SessionRecord).where(SessionRecord.id == session_id).values(created_at=datetime(2020, 1, 1))
        )


def test_a_failed_join_can_be_re_run(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        session_id = await _failed_join(container)

        async def no_dispatch(_job):
            return None

        container.jobs._dispatch = no_dispatch  # the join itself is tested elsewhere
        await container.session_maintenance.rerun_session(session_id)

        assert (await container.sessions.read(session_id))["status"] == "queued"
        jobs = await container.jobs.repository.list_for_session(session_id)
        active = [j for j in jobs if j["status"] == "queued"]
        assert [j["taskType"] for j in active] == [TaskType.STITCH_RECORDING]
        assert active[0]["payload"]["autoProcess"] is True
        assert active[0]["payload"]["uploadId"]
        # The parts are what the join reads; a re-run never deletes them.
        assert len(committed_files(container)) == 4
        await container.shutdown()

    asyncio.run(_run())


def test_retention_purges_the_parts_of_a_join_that_never_finished(tmp_path) -> None:
    async def _run() -> None:
        container = create_container(_settings_with_retention(tmp_path, retention_days=30))
        await _init(container)
        stub_ffprobe(container)

        async def no_dispatch(_job):
            return None

        container.jobs.start_job = no_dispatch
        session_id = await _failed_join(container)

        await _age(container, session_id)

        assert await container.session_maintenance.run_video_retention_sweep() == 1
        assert [p.name for p in committed_files(container)] == ["case.pdf"]
        files = (await container.sessions.read(session_id))["files"]
        assert "videoParts" not in files and files["videoPartsPurgedAt"]
        # Nothing is left to join, so a re-run is refused rather than queued.
        with pytest.raises(AppError):
            await container.session_maintenance.rerun_session(session_id)
        assert await container.session_maintenance.run_video_retention_sweep() == 0
        await container.shutdown()

    asyncio.run(_run())


def test_retention_leaves_the_parts_of_a_join_still_waiting_to_run(tmp_path) -> None:
    async def _run() -> None:
        container = create_container(_settings_with_retention(tmp_path, retention_days=30))
        await _init(container)
        stub_ffprobe(container)

        async def no_dispatch(_job):
            return None

        container.jobs.start_job = no_dispatch
        upload_id, session_id = await _joined_upload(container)
        await container.async_uploads.complete(upload_id, CompleteUploadRequest())
        await settled(container, session_id)

        def settle(current):
            current["status"] = "failed"  # the record no longer says in flight; the job row still does

        await container.sessions.update(session_id, settle)
        await _age(container, session_id)

        assert await container.session_maintenance.run_video_retention_sweep() == 0
        assert len(committed_files(container)) == 4
        await container.shutdown()

    asyncio.run(_run())


# --- routes ---------------------------------------------------------------------


def test_limits_publish_the_part_cap_and_probe_reads_the_first_part(tmp_path) -> None:
    client = build_test_client(tmp_path)
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/uploads/limits", headers=headers).json()["maxStitchParts"] == MAX_STITCH_PARTS

    initiated = client.post(
        "/api/uploads/initiate",
        headers=headers,
        json={"files": [_video("a.mp4", 10), _video("b.mp4", 10), CASE]},
    )
    assert initiated.status_code == 201, initiated.text
    body = initiated.json()
    assert [f["originalName"] for f in body["fileUploads"]] == ["a.mp4", "b.mp4", "case.pdf"]
    probe = client.get(f"/api/uploads/{body['uploadId']}/probe", headers=headers)
    assert probe.status_code == 200
    assert probe.json()["status"] == "pending"  # no bytes of part 1 yet

    refused = client.post(
        "/api/uploads/initiate", headers=headers, json={"files": [_video(f"{n}.mp4") for n in range(21)] + [CASE]}
    )
    assert refused.status_code == 400  # the route's own validation answer
    assert "At most 20" in refused.text


def test_three_parts_transfer_and_assemble_through_the_routes(tmp_path) -> None:
    client = build_test_client(tmp_path)
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    container = client.app.state.container
    stub_ffprobe(container)

    async def no_dispatch(_job):
        return None

    container.jobs.start_job = no_dispatch

    initiated = client.post(
        "/api/uploads/initiate",
        headers=headers,
        json={
            "autoProcess": True,
            "files": [*(_video(f"part{n}.mp4", len(b)) for n, b in enumerate(PARTS)), {**CASE}],
        },
    )
    assert initiated.status_code == 201, initiated.text
    body = initiated.json()
    for plan, data in zip(body["fileUploads"], [*PARTS, PDF]):
        sent = client.put(f"/api/uploads/{body['uploadId']}/parts/1?fileId={plan['fileId']}", headers=headers, content=data)
        assert sent.status_code == 200, sent.text
    assert client.post(f"/api/uploads/{body['uploadId']}/complete", headers=headers, json={}).status_code == 202
    asyncio.run(container.async_uploads._assemble_and_dispatch(body["uploadId"], True))

    session = asyncio.run(container.sessions.read(body["session"]["id"]))
    assert session["status"] == "queued"
    assert [p["originalName"] for p in session["files"]["videoParts"]] == ["part0.mp4", "part1.mp4", "part2.mp4"]
    shown = client.get(f"/api/sessions/{session['id']}", headers=headers)
    assert shown.status_code == 200, shown.text
    listed = client.get("/api/sessions", headers=headers)
    assert listed.status_code == 200, listed.text
    assert [row["id"] for row in listed.json()["sessions"]] == [session["id"]]
