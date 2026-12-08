"""Session lifecycle: what retention may purge, what a re-run keeps, and the
periodic upload-expiry sweep.

* M5 - the video-retention sweep never takes the source from a session a run
  (or an upload) is still using, and the boot sweep runs after job recovery.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.core.tasks import periodic_loop
from app.services import container as container_module
from app.services.container import ContainerRole, create_container


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    overrides.setdefault("session_video_retention_days", 365)
    return Settings(
        root_dir=tmp_path,
        backend_root=tmp_path,
        auth_bcrypt_rounds=4,
        default_admin_password="admin",
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        scorer_python_bin="python",
        app_database_url="",
        database_url="",
        **overrides,
    )


async def _init(container) -> None:
    await container.artifacts.ensure_storage_layout()
    await container.storage.ensure_layout()
    await container.orm_database.initialize()


async def _old_session(container, tmp_path: Path, session_id: str, status: str, **extra: Any) -> Path:
    video = tmp_path / f"{session_id}.mp4"
    video.write_text("x", encoding="utf-8")
    await container.sessions.write(
        {
            "id": session_id,
            "name": session_id,
            "status": status,
            "createdAt": "2020-01-01T00:00:00Z",
            "files": {"video": {"fileName": video.name, "absolutePath": str(video)}},
            "outputs": {},
            **extra,
        }
    )
    return video


# --- M5 ---------------------------------------------------------------------


@pytest.mark.parametrize("status", ["waiting_for_upload", "uploading", "assembling", "queued", "processing"])
def test_retention_never_purges_an_old_session_that_is_in_use(tmp_path, status) -> None:
    async def _run() -> None:
        container = create_container(_settings(tmp_path))
        await _init(container)
        video = await _old_session(container, tmp_path, "busy", status)

        assert await container.session_maintenance.run_video_retention_sweep() == 0
        assert video.exists()
        # ...and the guard is not only the candidate query: asked directly, it still refuses.
        assert await container.session_maintenance.purge_expired_video("busy") is False
        assert video.exists()
        await container.shutdown()

    asyncio.run(_run())


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_retention_still_purges_old_finished_sessions(tmp_path, status) -> None:
    async def _run() -> None:
        container = create_container(_settings(tmp_path))
        await _init(container)
        video = await _old_session(container, tmp_path, "done", status)

        assert await container.session_maintenance.run_video_retention_sweep() == 1
        assert not video.exists()
        await container.shutdown()

    asyncio.run(_run())


def test_a_session_that_goes_in_flight_between_listing_and_purge_is_skipped(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container = create_container(_settings(tmp_path))
        await _init(container)
        video = await _old_session(container, tmp_path, "raced", "completed")
        repository = container.sessions.repository
        original = repository.list_video_retention_candidates

        async def list_then_requeue(*args: Any, **kwargs: Any) -> list[str]:
            candidates = await original(*args, **kwargs)
            await container.sessions.update("raced", lambda s: s.__setitem__("status", "queued"))
            return candidates

        monkeypatch.setattr(repository, "list_video_retention_candidates", list_then_requeue)

        assert await container.session_maintenance.run_video_retention_sweep() == 0
        assert video.exists()
        assert not ((await container.sessions.read("raced"))["files"]["video"].get("purgedAt"))
        await container.shutdown()

    asyncio.run(_run())


def test_purged_at_is_not_recorded_when_the_delete_fails(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container = create_container(_settings(tmp_path))
        await _init(container)
        await _old_session(container, tmp_path, "stuck", "completed", files={
            "video": {"fileName": "v.mp4", "absolutePath": str(tmp_path / "stuck.mp4"),
                      "storageRef": {"provider": "gcs", "key": "k"}},
        })

        async def boom(_ref: Any) -> None:
            raise RuntimeError("bucket unreachable")

        monkeypatch.setattr(container.session_maintenance.storage, "delete_committed_object", boom)

        assert await container.session_maintenance.run_video_retention_sweep() == 0
        assert not (await container.sessions.read("stuck"))["files"]["video"].get("purgedAt")
        await container.shutdown()

    asyncio.run(_run())


def test_boot_retention_sweep_runs_after_job_recovery(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        container = create_container(_settings(tmp_path, job_queue_backend="local"))
        order: list[str] = []

        async def stub(name: str) -> int:
            order.append(name)
            return 0

        monkeypatch.setattr(container_module, "run_database_migrations", lambda *_a, **_k: stub("migrate"))
        monkeypatch.setattr(container.session_maintenance, "run_video_retention_sweep", lambda: stub("retention"))
        original_startup = container.jobs.startup

        async def jobs_startup(**kwargs: Any) -> None:
            await original_startup(**kwargs)
            order.append("jobs")

        monkeypatch.setattr(container.jobs, "startup", jobs_startup)
        await container.artifacts.ensure_storage_layout()
        await container.orm_database.initialize()
        try:
            await container.startup(role=ContainerRole.API)
        finally:
            await container.shutdown()
        assert order.index("retention") > order.index("jobs")

    asyncio.run(_run())


# --- M28: expired uploads are reclaimed on a timer ---------------------------


def test_periodic_loop_repeats_and_survives_a_failing_sweep() -> None:
    async def _run() -> None:
        calls = 0
        ticked = asyncio.Event()

        async def sweep() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("one bad sweep")
            if calls >= 3:
                ticked.set()

        task = asyncio.create_task(periodic_loop(0.001, sweep, description="Test sweep"))
        await asyncio.wait_for(ticked.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert calls >= 3

    asyncio.run(_run())


def _boot_with_expiry_counter(tmp_path, monkeypatch, role: ContainerRole, **overrides: Any):
    container = create_container(_settings(tmp_path, job_queue_backend="hatchet", **overrides))
    calls = {"expiry": 0}

    async def expiry() -> None:
        calls["expiry"] += 1

    async def noop(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(container_module, "run_database_migrations", noop)
    monkeypatch.setattr(container.async_uploads, "recover_stale_assembling_uploads", noop)
    monkeypatch.setattr(container.async_uploads, "recover_expired_uploads", expiry)
    monkeypatch.setattr(container.transcription, "prefetch_selected_engine", noop)

    async def boot() -> int:
        await container.artifacts.ensure_storage_layout()
        await container.orm_database.initialize()
        try:
            await container.startup(role=role)
            startup_calls = calls["expiry"]
            await asyncio.sleep(0.2)
            return startup_calls
        finally:
            await container.shutdown()

    return container, calls, boot


def test_api_role_sweeps_expired_uploads_on_a_timer(tmp_path, monkeypatch) -> None:
    container, calls, boot = _boot_with_expiry_counter(
        tmp_path, monkeypatch, ContainerRole.API, upload_expiry_sweep_interval_seconds=0.02,
    )
    startup_calls = asyncio.run(boot())
    assert startup_calls == 1, "the startup sweep stays"
    assert calls["expiry"] >= startup_calls + 2, "the timer never repeated the sweep"
    assert container.background.active_count == 0, "shutdown left the timer running"


def test_a_zero_interval_disables_the_upload_expiry_timer(tmp_path, monkeypatch) -> None:
    _, calls, boot = _boot_with_expiry_counter(
        tmp_path, monkeypatch, ContainerRole.API, upload_expiry_sweep_interval_seconds=0,
    )
    assert asyncio.run(boot()) == 1
    assert calls["expiry"] == 1


def test_worker_role_does_not_start_the_upload_expiry_timer(tmp_path, monkeypatch) -> None:
    _, calls, boot = _boot_with_expiry_counter(
        tmp_path, monkeypatch, ContainerRole.WORKER, upload_expiry_sweep_interval_seconds=0.02,
    )
    asyncio.run(boot())
    assert calls["expiry"] == 0
