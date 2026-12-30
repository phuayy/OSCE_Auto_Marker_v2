"""A job adopts its prepared sources without undoing what landed meanwhile (S2).

``prepare_session_sources`` can take minutes (a bucket download). The job used
to write back the whole ``files`` subtree it had read before that wait, so a
``prepare_media`` run that finished meanwhile lost its media, poster and
playback records, and a case-study swap the API had answered 200 to was
reverted. Only the local paths of a source that is still the same object may be
written, on the row as it is then.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.test_routes import build_test_client

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


def _file(key: str, name: str, **extra: Any) -> dict[str, Any]:
    return {
        "originalName": name,
        "absolutePath": None,
        "storageRef": {"provider": "gcs", "key": key, "sizeBytes": 1, "localPath": None},
        **extra,
    }


class _BucketDownload:
    """``prepare_session_sources`` as a cold worker sees it on a bucket: the
    local paths are only known once a download, held open here, has ended."""

    def __init__(self, container: Any, cache: Path) -> None:
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.cache = cache
        container.storage.prepare_session_sources = self

    def path(self, key: str) -> str:
        return str(self.cache / key)

    async def __call__(self, session: dict[str, Any]) -> dict[str, Any]:
        self.started.set()
        await self.finish.wait()
        for kind in ("video", "caseStudy"):
            meta = (session.get("files") or {}).get(kind)
            if meta:
                meta["absolutePath"] = meta["storageRef"]["localPath"] = self.path(meta["storageRef"]["key"])
        return session


def _run_with_write_during_download(tmp_path, files: dict[str, Any], write, *, task_type="prepare_media"):
    """Start ``task_type``, run ``write(client, container)`` while its sources
    download, then let it end. Returns ``(download, files the row ends with)``."""
    client = build_test_client(tmp_path)
    container = client.app.state.container

    async def scenario():
        download = _BucketDownload(container, tmp_path / "cache")

        async def handler(*_args: Any, **_kwargs: Any) -> None:
            return None

        container.pipeline.prepare_media_by_id = container.pipeline.process_session_by_id = handler
        await container.sessions.write(
            {"id": "s1", "name": "S", "status": "uploaded", "outputs": {}, "files": files}
        )
        job = await container.jobs.enqueue("s1", task_type, {})
        task = container.jobs._tasks[job["id"]]
        await asyncio.wait_for(download.started.wait(), 10)
        await write(client, container)
        download.finish.set()
        await asyncio.wait_for(task, 10)
        assert (await container.jobs.read(job["id"]))["status"] == "succeeded"
        return download, (await container.sessions.read("s1"))["files"]

    return asyncio.run(scenario())


async def _put_case_study(client: Any) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://t") as http:
        login = await http.post("/api/auth/login", json={"username": "admin", "password": "admin"})
        return await http.put(
            "/api/sessions/s1/case-study",
            headers={"Authorization": f"Bearer {login.json()['token']}"},
            files={"caseStudy": ("new.pdf", PDF, "application/pdf")},
        )


def test_media_records_written_during_the_download_are_kept(tmp_path) -> None:
    records = {"media": {"status": "ready"}, "poster": {"url": "/p.jpg"}, "playback": {"url": "/copy.mp4"}}

    async def media_finishes(_client, container) -> None:
        await container.sessions.update("s1", lambda s: s["files"]["video"].update(records))

    download, files = _run_with_write_during_download(
        tmp_path,
        {"video": _file("v", "v.mp4", media={"status": "running"}), "caseStudy": _file("c", "old.pdf")},
        media_finishes,
        task_type="process_session",
    )

    assert {name: files["video"].get(name) for name in records} == records
    for kind, key in (("video", "v"), ("caseStudy", "c")):
        assert files[kind]["absolutePath"] == files[kind]["storageRef"]["localPath"] == download.path(key)


def test_a_case_study_swapped_during_the_download_is_kept(tmp_path) -> None:
    answers: list[httpx.Response] = []

    async def swap(client, _container) -> None:
        answers.append(await _put_case_study(client))

    download, files = _run_with_write_during_download(
        tmp_path, {"video": _file("v", "v.mp4"), "caseStudy": _file("c", "old.pdf")}, swap
    )

    assert answers[0].status_code == 200
    swapped = files["caseStudy"]
    assert swapped["originalName"] == "new.pdf"
    assert Path(swapped["absolutePath"]).read_bytes() == PDF, "the new record was pointed at the old PDF"
    assert files["video"]["absolutePath"] == download.path("v")


def test_the_run_that_marks_a_session_cannot_have_its_case_study_swapped(tmp_path) -> None:
    """The content scorer reads the row's case study, so it is one file for the
    whole run: the swap is refused from before the run reads the session. A
    guard, not a regression test: the refusal was already right, so it also
    passes without the fix."""
    answers: list[httpx.Response] = []

    async def swap(client, _container) -> None:
        answers.append(await _put_case_study(client))

    download, files = _run_with_write_during_download(
        tmp_path,
        {"video": _file("v", "v.mp4"), "caseStudy": _file("c", "old.pdf")},
        swap,
        task_type="process_session",
    )

    assert answers[0].status_code == 409
    assert files["caseStudy"]["originalName"] == "old.pdf"
    assert files["caseStudy"]["absolutePath"] == download.path("c")


@pytest.mark.parametrize(
    ("change", "expected_path"),
    [
        (lambda files: files["video"].update(purgedAt="2026-01-01T00:00:00Z"), None),
        (lambda files: files.update(video=_file("other", "joined.mp4")), None),
        (lambda files: files.update(video=None), "gone"),
    ],
    ids=["purged", "another-object", "removed"],
)
def test_a_path_is_never_written_onto_a_source_that_changed(tmp_path, change, expected_path) -> None:
    async def write(_client, container) -> None:
        await container.sessions.update("s1", lambda s: change(s["files"]))

    download, files = _run_with_write_during_download(
        tmp_path, {"video": _file("v", "v.mp4"), "caseStudy": _file("c", "old.pdf")}, write
    )

    video = files["video"]
    if expected_path == "gone":
        assert video is None
    else:
        assert video["absolutePath"] is None and video["storageRef"]["localPath"] is None
    assert files["caseStudy"]["absolutePath"] == download.path("c")


def test_recording_parts_released_during_the_download_stay_released(tmp_path) -> None:
    async def release_parts(_client, container) -> None:
        def drop(session: dict[str, Any]) -> None:
            del session["files"]["videoParts"]

        await container.sessions.update("s1", drop)

    _, files = _run_with_write_during_download(
        tmp_path,
        {"video": _file("v", "joined.mp4"), "caseStudy": _file("c", "old.pdf"), "videoParts": [_file("p", "1.mp4")]},
        release_parts,
    )

    assert "videoParts" not in files
