"""Re-detect: new detection settings for a long recording, queued as Re-run segmentation.

The settings are written in the admission write itself, so a request that is
refused (409/422) leaves the session's previous settings exactly as they were.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.rate_limit import FixedWindowRateLimiter
from app.schemas.uploads import DetectionSettingsFields, InitiateUploadRequest, RedetectRequest

from tests.test_routes import build_test_client

PREVIOUS = {
    "segmentation": "bells",
    "segmentationOptions": None,
    "regionFocusOptions": None,
}


def _client(tmp_path: Path, *, units: int = 5):
    client = build_test_client(tmp_path, local_job_auto_start=False)
    container = client.app.state.container
    container.expensive_operation_rate_limiter = FixedWindowRateLimiter(max_attempts=units, window_seconds=3600)
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    return client, container, {"Authorization": f"Bearer {token}"}


def _session(tmp_path: Path, session_id: str = "long-1", **overrides: Any) -> dict[str, Any]:
    video = tmp_path / f"{session_id}.mp4"
    video.write_bytes(b"video")
    session = {
        "id": session_id,
        "name": session_id,
        "status": "cropped",
        "workflow": "long",
        **PREVIOUS,
        "files": {"video": {"fileName": video.name, "absolutePath": str(video)}},
        "outputs": {"videoClips": [{"id": "c1", "isDraft": True}]},
    }
    session.update(overrides)
    return session


def _seed(container, session: dict[str, Any]) -> None:
    asyncio.run(container.sessions.write(session))


def _jobs(container, session_id: str) -> list[dict[str, Any]]:
    return asyncio.run(container.jobs.list_jobs(session_id))


def _assert_untouched(container, session_id: str) -> None:
    stored = asyncio.run(container.sessions.read(session_id))
    assert {key: stored[key] for key in PREVIOUS} == PREVIOUS
    assert stored["status"] != "queued"


def test_person_settings_are_persisted_and_segmentation_is_queued(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _session(tmp_path))

    response = client.post(
        "/api/sessions/long-1/redetect",
        headers=headers,
        json={
            "segmentation": "person",
            "segmentationOptions": {"preset": "solo"},
            "regionFocusOptions": {"leftEnabled": True, "leftRatio": 0.6, "rightEnabled": False},
        },
    )

    assert response.status_code == 202, response.json()
    assert response.json()["job"]["taskType"] == "auto_crop"
    stored = asyncio.run(container.sessions.read("long-1"))
    assert stored["status"] == "queued"
    assert stored["segmentation"] == "person"
    assert stored["segmentationOptions"]["preset"] == "solo"
    assert stored["segmentationOptions"]["minPeople"] == 1
    assert stored["regionFocusOptions"]["rightEnabled"] is False
    jobs = _jobs(container, "long-1")
    assert [job["taskType"] for job in jobs] == ["auto_crop"]
    assert jobs[0]["payload"]["segmentation"] == "person"
    assert jobs[0]["payload"]["rerun"] is True


def test_custom_preset_resolves_the_operators_numbers(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _session(tmp_path))

    response = client.post(
        "/api/sessions/long-1/redetect",
        headers=headers,
        json={
            "segmentation": "human",
            "segmentationOptions": {"preset": "custom", "minPeople": 3, "minBoxHeightRatio": 0.25, "minSessionSeconds": 45},
        },
    )

    assert response.status_code == 202, response.json()
    options = asyncio.run(container.sessions.read("long-1"))["segmentationOptions"]
    assert (options["preset"], options["minPeople"], options["minBoxHeightRatio"], options["minSessionSeconds"]) == (
        "custom", 3, 0.25, 45,
    )


def test_bells_clears_both_option_blocks(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _session(tmp_path, segmentation="person", segmentationOptions={"preset": "solo"}))

    response = client.post(
        "/api/sessions/long-1/redetect",
        headers=headers,
        json={"segmentation": "bells", "segmentationOptions": {"preset": "solo"}, "regionFocusOptions": {"leftEnabled": True}},
    )

    assert response.status_code == 202, response.json()
    stored = asyncio.run(container.sessions.read("long-1"))
    assert (stored["segmentation"], stored["segmentationOptions"], stored["regionFocusOptions"]) == ("bells", None, None)
    assert _jobs(container, "long-1")[0]["payload"]["segmentation"] == "bells"


@pytest.mark.parametrize(
    "session",
    [
        {"id": "std", "workflow": "standard", "status": "completed", "outputs": {}},
        {"id": "child", "workflow": "long", "status": "completed", "parentSessionId": "long-1", "outputs": {}},
    ],
    ids=["standard", "clip-child"],
)
def test_only_a_recording_split_into_clips_can_be_redetected(tmp_path: Path, session: dict[str, Any]) -> None:
    client, container, headers = _client(tmp_path)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    _seed(container, {**session, **PREVIOUS, "files": {"video": {"fileName": "v.mp4", "absolutePath": str(video)}}})

    response = client.post(f"/api/sessions/{session['id']}/redetect", headers=headers, json={"segmentation": "person"})

    assert response.status_code == 409
    assert "re-detected" in response.json()["detail"]
    stored = asyncio.run(container.sessions.read(session["id"]))
    assert stored["segmentation"] == "bells" and stored["status"] == session["status"]
    assert _jobs(container, session["id"]) == []


def test_in_flight_recording_is_refused_and_unchanged(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _session(tmp_path, status="processing"))

    response = client.post("/api/sessions/long-1/redetect", headers=headers, json={"segmentation": "person"})

    assert response.status_code == 409
    stored = asyncio.run(container.sessions.read("long-1"))
    assert stored["segmentation"] == "bells" and stored["status"] == "processing"


def test_a_live_clip_export_occupies_the_recording(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _session(tmp_path))
    asyncio.run(container.jobs.enqueue("long-1", "export_clips", {}))

    response = client.post("/api/sessions/long-1/redetect", headers=headers, json={"segmentation": "person"})

    assert response.status_code == 409
    _assert_untouched(container, "long-1")
    assert [job["taskType"] for job in _jobs(container, "long-1")] == ["export_clips"]


def test_both_region_sides_disabled_is_a_validation_error(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _session(tmp_path))

    response = client.post(
        "/api/sessions/long-1/redetect",
        headers=headers,
        json={"segmentation": "person", "regionFocusOptions": {"leftEnabled": False, "rightEnabled": False}},
    )

    assert response.status_code in {400, 422}
    _assert_untouched(container, "long-1")


def test_segmentation_is_required(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _session(tmp_path))

    assert client.post("/api/sessions/long-1/redetect", headers=headers, json={}).status_code in {400, 422}


def test_redetect_spends_the_budget_only_when_admitted(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path, units=1)
    _seed(container, _session(tmp_path, "busy", status="processing"))
    _seed(container, _session(tmp_path, "ok"))
    body = {"segmentation": "person"}

    assert client.post("/api/sessions/busy/redetect", headers=headers, json=body).status_code == 409
    assert client.post("/api/sessions/ok/redetect", headers=headers, json=body).status_code == 202
    _seed(container, _session(tmp_path, "later"))
    assert client.post("/api/sessions/later/redetect", headers=headers, json=body).status_code == 429


def test_upload_and_redetect_share_the_detection_validators() -> None:
    upload = InitiateUploadRequest(
        workflow="long",
        segmentation="human",
        segmentationOptions='{"preset": "solo"}',
        files=[
            {"kind": "video", "originalName": "a.mp4", "mimeType": "video/mp4", "sizeBytes": 1},
            {"kind": "caseStudy", "originalName": "c.pdf", "mimeType": "application/pdf", "sizeBytes": 1},
        ],
    )
    redetect = RedetectRequest(segmentation="human", segmentationOptions='{"preset": "solo"}')

    assert isinstance(upload, DetectionSettingsFields) and isinstance(redetect, DetectionSettingsFields)
    assert upload.session_fields() == redetect.session_fields()
    assert redetect.session_fields()["segmentation"] == "person"
    with pytest.raises(ValidationError):
        RedetectRequest(segmentation="")
