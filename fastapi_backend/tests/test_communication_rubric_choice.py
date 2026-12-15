"""A session's communication rubric version: chosen at upload, changeable until
the session's communication is marked, inherited by clip children, and the
version the communication scorer is handed.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from app.core.exceptions import AppError
from app.domain.communication_rubric import RubricChangeKind
from app.domain.communication_rubric_choice import (
    communication_rubric_choice,
    ensure_communication_rubric_changeable,
)
from tests.test_case_study_swap import _auth
from tests.test_clip_assess_idempotent import _build, _children
from tests.test_communication_rubric_versions import _rubric, _service
from tests.test_routes import build_test_client


def _activate(container, title: str) -> dict[str, Any]:
    return asyncio.run(
        container.rubrics.versions.activate(
            _rubric(title), change_kind=RubricChangeKind.UPLOAD, rubric_asset_id=None
        )
    )


def _seed(client, session_id: str = "s1", **overrides: Any) -> None:
    session = {
        "id": session_id,
        "name": f"Session {session_id}",
        "createdAt": "2026-01-01T00:00:00Z",
        "status": "uploaded",
        "workflow": "standard",
        "outputs": {},
        **overrides,
    }
    asyncio.run(client.app.state.container.sessions.write(session))


def _put(client, session_id: str, version_id: str):
    return client.put(
        f"/api/sessions/{session_id}/communication-rubric",
        headers=_auth(client),
        json={"versionId": version_id},
    )


def _initiate(client, **extra: Any):
    return client.post(
        "/api/uploads/initiate",
        headers=_auth(client),
        json={
            "workflow": "standard",
            "files": [
                {"kind": "video", "originalName": "a.mp4", "mimeType": "video/mp4", "sizeBytes": 1024},
                {"kind": "caseStudy", "originalName": "c.pdf", "mimeType": "application/pdf", "sizeBytes": 1024},
            ],
            **extra,
        },
    )


# --- upload -----------------------------------------------------------------


def test_upload_defaults_to_the_active_version(tmp_path) -> None:
    client = build_test_client(tmp_path)
    container = client.app.state.container
    _activate(container, "v1")
    latest = _activate(container, "v2")

    response = _initiate(client)

    assert response.status_code == 201, response.text
    choice = response.json()["session"]["communicationRubric"]
    assert choice == {"versionId": latest["id"], "versionNumber": 2}


def test_upload_can_pin_a_past_version(tmp_path) -> None:
    client = build_test_client(tmp_path)
    container = client.app.state.container
    first = _activate(container, "v1")
    _activate(container, "v2")

    response = _initiate(client, communicationRubricVersionId=first["id"])

    assert response.status_code == 201, response.text
    session_id = response.json()["session"]["id"]
    stored = asyncio.run(container.sessions.read(session_id))
    assert stored["communicationRubric"] == {"versionId": first["id"], "versionNumber": 1}


def test_upload_with_an_unknown_version_is_refused(tmp_path) -> None:
    client = build_test_client(tmp_path)
    _activate(client.app.state.container, "v1")

    response = _initiate(client, communicationRubricVersionId="missing")

    assert response.status_code == 400
    assert "Communication rubric version not found" in response.json()["detail"]


# --- change after upload ----------------------------------------------------


def test_change_pins_the_chosen_version(tmp_path) -> None:
    client = build_test_client(tmp_path)
    container = client.app.state.container
    first = _activate(container, "v1")
    second = _activate(container, "v2")
    _seed(client, communicationRubric=communication_rubric_choice(second))

    response = _put(client, "s1", first["id"])

    assert response.status_code == 200, response.text
    choice = response.json()["session"]["communicationRubric"]
    assert choice["versionId"] == first["id"]
    assert choice["versionNumber"] == 1
    assert choice["changedAt"]
    stored = asyncio.run(container.sessions.read("s1"))
    assert stored["communicationRubric"]["versionId"] == first["id"]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"parentSessionId": "s0"}, "recording it was cut from"),
        ({"status": "processing"}, "being processed"),
        ({"outputs": {"communicationScores": {"file": "x"}}}, "communication marks were made"),
    ],
)
def test_refusals_by_session_state(tmp_path, overrides, message) -> None:
    client = build_test_client(tmp_path)
    version = _activate(client.app.state.container, "v1")
    _seed(client, **overrides)

    response = _put(client, "s1", version["id"])

    assert response.status_code == 409
    assert message in response.json()["detail"]
    stored = asyncio.run(client.app.state.container.sessions.read("s1"))
    assert "communicationRubric" not in stored


def test_content_marks_alone_do_not_block_the_change(tmp_path) -> None:
    client = build_test_client(tmp_path)
    version = _activate(client.app.state.container, "v1")
    _seed(client, status="completed", outputs={"scores": {"file": "x"}})

    assert _put(client, "s1", version["id"]).status_code == 200


def test_an_export_job_occupying_the_session_refuses_the_change(tmp_path) -> None:
    client = build_test_client(tmp_path)
    version = _activate(client.app.state.container, "v1")
    _seed(client)
    asyncio.run(client.app.state.container.jobs.enqueue("s1", "export_clips", {}, auto_start=False))

    assert _put(client, "s1", version["id"]).status_code == 409


def test_unknown_version_and_unknown_session_are_404(tmp_path) -> None:
    client = build_test_client(tmp_path)
    version = _activate(client.app.state.container, "v1")
    _seed(client)

    assert _put(client, "s1", "missing").status_code == 404
    assert _put(client, "nope", version["id"]).status_code == 404


def test_the_eligibility_rule_is_one_function() -> None:
    ensure_communication_rubric_changeable({"status": "completed", "outputs": {"scores": {"file": "x"}}})
    with pytest.raises(AppError):
        ensure_communication_rubric_changeable({"status": "queued"})


# --- clip children inherit the recording's choice ---------------------------

CHOICE = {"versionId": "v-1", "versionNumber": 1}


def test_a_clip_child_carries_the_recordings_choice(tmp_path) -> None:
    service, store, _jobs, _maintenance, _tmp = _build(tmp_path)
    store.sessions["parent-1"]["communicationRubric"] = CHOICE

    asyncio.run(service.assess_clip("parent-1", "clip-a"))

    assert _children(store)[0]["communicationRubric"] == CHOICE


def test_re_assessing_a_finished_child_adopts_a_changed_choice(tmp_path) -> None:
    service, store, _jobs, _maintenance, _tmp = _build(tmp_path)
    asyncio.run(service.assess_clip("parent-1", "clip-a"))
    child_id = _children(store)[0]["id"]
    store.sessions[child_id]["status"] = "completed"
    store.sessions["parent-1"]["communicationRubric"] = CHOICE

    asyncio.run(service.assess_clip("parent-1", "clip-a"))

    assert store.sessions[child_id]["communicationRubric"] == CHOICE


# --- what the scorer is handed ----------------------------------------------


def test_scoring_rubric_of_a_pinned_version_is_that_version(tmp_path) -> None:
    service, _database = _service(tmp_path)
    first = asyncio.run(service.versions.activate(_rubric("v1"), change_kind=RubricChangeKind.UPLOAD, rubric_asset_id=None))
    asyncio.run(service.versions.activate(_rubric("v2"), change_kind=RubricChangeKind.UPLOAD, rubric_asset_id=None))

    payload, path = asyncio.run(service.scoring_rubric(communication_rubric_choice(first)))

    assert payload["title"] == "v1"
    assert payload["rubric_version"] == {"id": first["id"], "number": 1}
    assert path != service.settings.paths.communication_rubric_json_path
    assert json.loads(Path(path).read_text(encoding="utf-8")) == payload


def test_scoring_rubric_with_no_choice_is_the_active_one(tmp_path) -> None:
    service, _database = _service(tmp_path)
    asyncio.run(service.versions.activate(_rubric("v1"), change_kind=RubricChangeKind.UPLOAD, rubric_asset_id=None))
    latest = asyncio.run(service.versions.activate(_rubric("v2"), change_kind=RubricChangeKind.UPLOAD, rubric_asset_id=None))

    payload, path = asyncio.run(service.scoring_rubric(None))

    assert payload["rubric_version"]["id"] == latest["id"]
    assert path == service.settings.paths.communication_rubric_json_path


def test_scoring_rubric_of_a_vanished_version_fails_without_retry(tmp_path) -> None:
    service, _database = _service(tmp_path)

    with pytest.raises(AppError) as raised:
        asyncio.run(service.scoring_rubric({"versionId": "gone", "versionNumber": 9}))

    assert raised.value.retryable is False
