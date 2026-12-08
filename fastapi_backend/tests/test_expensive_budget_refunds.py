"""The hourly expensive-operation budget is spent by admitted work, not by refusals (M6).

``require_expensive_operation`` used to charge the account's
``RATE_LIMIT_RERUN_PER_HOUR`` budget before the handler ran, so a request the
handler then refused — a session already in flight (409), an upload over the
concurrent cap (429), an invalid body, a crash — had spent a unit for no work.
Ten clicks on a busy session's Re-run locked the account out of every expensive
action for an hour. The same happened, answered 2xx, to a "Run selected" batch
whose every clip was refused and to a "Save crop" on a clip not cut yet: both
queue nothing.

Every test here gives the account a budget of one unit, sends the request that
must not spend it, then shows the unit is still there (a real action is
admitted) and that the real action did spend it (the next one is refused 429).
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from app.core.exceptions import AppError
from app.core.rate_limit import FixedWindowRateLimiter

from tests.test_routes import build_test_client


VALID_UPLOAD = {
    "files": [
        {"kind": "video", "originalName": "station.mp4", "mimeType": "video/mp4", "sizeBytes": 1},
        {"kind": "caseStudy", "originalName": "case.pdf", "mimeType": "application/pdf", "sizeBytes": 1},
    ],
}


def _client(tmp_path: Path, *, units: int = 1, **settings: Any):
    # Queue only: these tests are about what the request is charged, not
    # whether the (absent) pipeline would then succeed.
    client = build_test_client(tmp_path, local_job_auto_start=False, **settings)
    container = client.app.state.container
    container.expensive_operation_rate_limiter = FixedWindowRateLimiter(max_attempts=units, window_seconds=3600)
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    return client, container, {"Authorization": f"Bearer {token}"}


def _startable(tmp_path: Path, session_id: str, **overrides: Any) -> dict[str, Any]:
    video = tmp_path / f"{session_id}.mp4"
    video.write_bytes(b"video")
    session = {
        "id": session_id,
        "name": session_id,
        "status": "uploaded",
        "workflow": "standard",
        "files": {"video": {"fileName": video.name, "absolutePath": str(video)}},
        "outputs": {},
    }
    session.update(overrides)
    return session


def _seed(container, *sessions: dict[str, Any]) -> None:
    for session in sessions:
        asyncio.run(container.sessions.write(session))


def _assert_unit_still_there_then_spent(client, container, tmp_path: Path, headers: dict[str, str]) -> None:
    """One real admission succeeds, and it spends the account's only unit."""
    _seed(container, _startable(tmp_path, "proof-a"), _startable(tmp_path, "proof-b"))
    admitted = client.post("/api/sessions/proof-a/process", headers=headers)
    assert admitted.status_code == 202, admitted.json()
    assert client.post("/api/sessions/proof-b/process", headers=headers).status_code == 429


def test_refused_starts_on_a_busy_session_leave_the_budget_for_a_real_one(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _startable(tmp_path, "busy", status="processing"))

    refused = [client.post("/api/sessions/busy/process", headers=headers).status_code for _ in range(10)]
    refused += [client.post("/api/sessions/busy/rerun", headers=headers).status_code for _ in range(10)]

    assert refused == [409] * 20
    _assert_unit_still_there_then_spent(client, container, tmp_path, headers)


def test_a_request_the_schema_refuses_spends_nothing(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _startable(tmp_path, "s1"))

    bad_upload = client.post("/api/uploads/initiate", headers=headers, json={"files": []})
    bad_batch = client.post("/api/sessions/s1/clips/assess", headers=headers, json={"clipIds": [""]})

    assert bad_upload.status_code == 400 and bad_batch.status_code == 400
    _assert_unit_still_there_then_spent(client, container, tmp_path, headers)


def test_an_upload_refused_by_the_concurrent_cap_does_not_spend_the_hourly_budget(tmp_path: Path) -> None:
    client, _container, headers = _client(tmp_path, units=2, max_concurrent_uploads_per_user=1)

    first = client.post("/api/uploads/initiate", headers=headers, json=VALID_UPLOAD)
    assert first.status_code == 201
    over_cap = client.post("/api/uploads/initiate", headers=headers, json=VALID_UPLOAD)
    assert over_cap.status_code == 429
    assert "in flight" in over_cap.json()["detail"], "refused by the upload cap, not by the hourly budget"
    assert client.delete(f"/api/uploads/{first.json()['uploadId']}", headers=headers).status_code == 200

    second = client.post("/api/uploads/initiate", headers=headers, json=VALID_UPLOAD)

    assert second.status_code == 201, second.json()
    assert client.post("/api/uploads/initiate", headers=headers, json=VALID_UPLOAD).status_code == 429


def test_an_upload_with_an_unacceptable_file_spends_nothing(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    not_a_video = {"files": [{**VALID_UPLOAD["files"][0], "originalName": "station.txt"}, VALID_UPLOAD["files"][1]]}

    refused = client.post("/api/uploads/initiate", headers=headers, json=not_a_video)

    assert refused.status_code == 400
    _assert_unit_still_there_then_spent(client, container, tmp_path, headers)


def _recording_with_a_draft_clip(tmp_path: Path) -> dict[str, Any]:
    """A long recording whose only clip is auto-crop's proposal: a range, no file."""
    return _startable(
        tmp_path,
        "rec",
        workflow="long",
        status="cropped",
        outputs={"videoClips": [{"id": "c1", "label": "Student 1", "kind": "session",
                                 "start": 10.0, "end": 200.0, "isDraft": True}]},
    )


def test_a_batch_whose_every_clip_is_refused_spends_nothing(tmp_path: Path) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _recording_with_a_draft_clip(tmp_path))

    batch = client.post("/api/sessions/rec/clips/assess", headers=headers, json={"clipIds": ["c1", "nope"]})

    assert batch.status_code == 202
    assert batch.json()["queued"] == 0 and batch.json()["failed"] == 2
    _assert_unit_still_there_then_spent(client, container, tmp_path, headers)


def test_saving_a_crop_on_a_clip_never_cut_spends_nothing(tmp_path: Path, monkeypatch) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _recording_with_a_draft_clip(tmp_path))

    async def duration(_path):
        return 600.0

    # ffprobe on the placeholder bytes is not what this test is about.
    monkeypatch.setattr(container.media, "get_video_duration_seconds", duration)

    moved = [
        client.post("/api/sessions/rec/clips/c1/recrop", headers=headers, json={"start": 20.0 + n, "end": 180.0})
        for n in range(3)
    ]

    assert [response.status_code for response in moved] == [200] * 3
    assert all(response.json()["job"] is None for response in moved)
    _assert_unit_still_there_then_spent(client, container, tmp_path, headers)


# Every route behind the budget, with the service call its handler makes. The
# handler is made to refuse through the service, then to succeed: the refusal
# must leave the one unit for the success, and the success must spend it.
ROUTES = [
    ("POST /sessions/{id}/rerun", "/api/sessions/s1/rerun", None, "session_maintenance", "rerun_session"),
    ("POST /sessions/{id}/auto-crop", "/api/sessions/s1/auto-crop", None, "session_maintenance", "start_auto_crop"),
    ("POST /sessions/{id}/process", "/api/sessions/s1/process", None, "session_maintenance", "start_processing"),
    ("POST /sessions/{id}/prepare-media", "/api/sessions/s1/prepare-media", None, "session_maintenance",
     "request_media_preparation"),
    ("POST /sessions/{id}/clips/manual", "/api/sessions/s1/clips/manual", {"boundaries": [60.0], "labels": []},
     "clips", "request_clip_export"),
    ("POST /sessions/{id}/clips/{clipId}/recrop", "/api/sessions/s1/clips/c1/recrop", {"start": 1.0, "end": 90.0},
     "clips", "request_clip_recrop"),
    ("POST /sessions/{id}/clips/assess", "/api/sessions/s1/clips/assess", {"clipIds": ["c1"]}, "clips",
     "assess_clips"),
    ("POST /sessions/{id}/clips/{clipId}/assess", "/api/sessions/s1/clips/c1/assess", None, "clips", "assess_clip"),
    ("POST /jobs/{id}/rerun", "/api/jobs/{job_id}/rerun", None, "jobs", "rerun"),
    ("POST /uploads/initiate", "/api/uploads/initiate", VALID_UPLOAD, "async_uploads", "initiate"),
]

REFUSALS = [
    AppError("This session is already being processed.", status_code=409),
    AppError("You already have 3 uploads in flight.", status_code=429),
    FileNotFoundError("Session not found."),
    RuntimeError("the handler crashed"),
]

# What a handler that admitted work answers: a job was queued (and, for the
# batch, at least one clip).
ADMITTED = {"job": {"id": "j-new", "status": "queued"}, "queued": 1, "failed": 0, "results": []}


@pytest.mark.parametrize(("label", "path", "body", "service", "method"), ROUTES, ids=[route[0] for route in ROUTES])
@pytest.mark.parametrize("refusal", REFUSALS, ids=lambda error: f"{type(error).__name__}-{getattr(error, 'status_code', '')}")
def test_every_expensive_route_refunds_a_refusal_and_charges_an_admission(
    tmp_path: Path, monkeypatch, label, path, body, service, method, refusal
) -> None:
    client, container, headers = _client(tmp_path)
    _seed(container, _startable(tmp_path, "s1"))
    job = asyncio.run(container.jobs.create_waiting_job("s1", "process_session", payload={}))
    path = path.format(job_id=job["id"])
    outcomes: list[Any] = [refusal, ADMITTED]

    async def handler(*_args, **_kwargs):
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return dict(ADMITTED)

    monkeypatch.setattr(getattr(container, service), method, handler)

    refused = client.post(path, headers=headers, json=body)
    admitted = client.post(path, headers=headers, json=body)
    over_budget = client.post(path, headers=headers, json=body)

    assert refused.status_code >= 400 and refused.status_code != 200
    assert admitted.status_code in {200, 201, 202}, f"{label}: the refusal spent the only unit ({admitted.json()})"
    assert over_budget.status_code == 429
    assert "Too many attempts" in over_budget.json()["error"]


def test_a_refund_gives_back_one_unit_once_and_nothing_after_the_window(monkeypatch) -> None:
    now = [100.0]
    monkeypatch.setattr("app.core.rate_limit.time.monotonic", lambda: now[0])
    limiter = FixedWindowRateLimiter(max_attempts=2, window_seconds=3600)

    first = limiter.check("a")
    limiter.check("a")  # same instant: an equal stamp
    first.refund()
    first.refund()  # a second refund must not take the other request's unit
    limiter.check("a")
    with pytest.raises(AppError) as spent:
        limiter.check("a")
    assert spent.value.status_code == 429

    now[0] += 3600
    late = limiter.check("a")
    limiter.check("a")
    now[0] += 3600
    late.refund()  # its window has passed: nothing to give back
    limiter.check("a")
    limiter.check("a")
    with pytest.raises(AppError):
        limiter.check("a")


@pytest.mark.parametrize(("outcome", "status", "spent"), [
    ("refused", 409, False),
    ("crashed", 500, False),
    ("admitted", 202, True),
])
def test_a_request_in_flight_holds_its_unit_so_racing_requests_cannot_overspend(
    tmp_path: Path, monkeypatch, outcome, status, spent
) -> None:
    """The unit is taken the moment a request is let in: while it is
    undecided, a racing request is refused 429, so concurrency can never admit
    more than the budget. It is handed back only once the first is refused."""
    client, container, headers = _client(tmp_path)
    _seed(container, *(_startable(tmp_path, session_id) for session_id in ("s1", "s2", "s3")))
    entered, release = threading.Event(), threading.Event()

    async def start_processing(session_id):
        if session_id == "s1":
            entered.set()
            await asyncio.to_thread(release.wait, 10)
            if outcome == "refused":
                raise AppError("This session is already being processed.", status_code=409)
            if outcome == "crashed":
                raise RuntimeError("the handler crashed")
        return dict(ADMITTED)

    monkeypatch.setattr(container.session_maintenance, "start_processing", start_processing)
    first: dict[str, int] = {}
    racer = threading.Thread(
        target=lambda: first.update(status=client.post("/api/sessions/s1/process", headers=headers).status_code)
    )
    racer.start()
    try:
        assert entered.wait(10)
        racing = client.post("/api/sessions/s2/process", headers=headers)
        assert racing.status_code == 429 and "Too many attempts" in racing.json()["error"]
    finally:
        release.set()
        racer.join(10)

    assert first["status"] == status
    after = client.post("/api/sessions/s3/process", headers=headers).status_code
    assert after == (429 if spent else 202)
