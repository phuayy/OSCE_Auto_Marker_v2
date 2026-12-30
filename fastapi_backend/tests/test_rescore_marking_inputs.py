"""A re-score marks the redone branches against the marking inputs as they are
now, not as they were at the first marking (audit C3).

* A clip child takes its recording's current case study (content) and
  communication rubric choice (communication) in the admission write, as a
  re-assessment of the clip does (``ClipService._resume_clip_child``) — through
  ``rescore_clips``, a single re-score of the child, and a Re-run of it.
* ``communicationRubricVersionId`` re-pins a session's communication rubric: the
  pin cannot otherwise change once communication marks exist, so without it no
  sequence of actions re-marks a session against an edited rubric. Unknown is a
  404 and nothing is admitted; it only goes with the communication branch.
* A kept branch keeps the input it was marked against.
"""

from __future__ import annotations

import asyncio
import io

import pytest
from starlette.datastructures import Headers, UploadFile

from app.core.exceptions import AppError
from app.domain.communication_rubric_choice import communication_rubric_choice
from app.domain.enums import OutputKey, ScoringBranch
from tests.test_session_rescore import (
    BOTH,
    COMMUNICATION,
    CONTENT,
    _admin_client,
    _child,
    _container,
    _hold_jobs,
    _long_recording,
    _scored_session,
    run,
)

RUBRIC = {
    "schema": "communication-rubric-v1",
    "title": "R",
    "criteria": [
        {"id": 1, "label": "Empathy", "indicators": ["x"]},
        {"id": 2, "label": "Clarity", "indicators": ["y"]},
    ],
    "scoring_scale": {"All": 3, "Most": 2, "Some": 1, "None": 0},
    "max_score": 6,
    "pass_threshold": 4,
    "criteria_count": 2,
}

OLD_CASE = {"originalName": "old.pdf", "fileName": "old.pdf", "absolutePath": "/cases/old.pdf"}
NEW_CASE = {"originalName": "new.pdf", "fileName": "new.pdf", "absolutePath": "/cases/new.pdf"}


async def _two_versions(container):
    versions = container.rubrics.versions
    v1 = await versions.activate(dict(RUBRIC, title="v1"), change_kind="upload", rubric_asset_id=None)
    v2 = await versions.activate(dict(RUBRIC, title="v2"), change_kind="edit", rubric_asset_id=None)
    return v1, v2


def _point_recording(choice, case):
    def mutate(session):
        session["communicationRubric"] = choice
        session.setdefault("files", {})["caseStudy"] = dict(case)

    return mutate


async def _recording_moved_on(container):
    """A recording whose clip child "a" was marked against v1 + old.pdf, and
    which has since been pointed at v2 + new.pdf."""
    v1, v2 = await _two_versions(container)
    await _long_recording(container, ["a"])
    await container.sessions.update("parent", _point_recording(communication_rubric_choice(v1), OLD_CASE))
    await _child(
        container, "a", communicationRubric=communication_rubric_choice(v1), files={"caseStudy": dict(OLD_CASE)},
    )
    await container.sessions.update("parent", _point_recording(communication_rubric_choice(v2), NEW_CASE))
    return v1, v2


def test_rescoring_clips_marks_them_against_the_recordings_current_inputs(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        _, v2 = await _recording_moved_on(container)

        outcome = await container.session_maintenance.rescore_clips("parent", BOTH)

        assert outcome["results"][0]["ok"], outcome
        child = await container.sessions.read("child-a")
        assert child["communicationRubric"]["versionId"] == v2["id"]
        assert child["files"]["caseStudy"]["fileName"] == "new.pdf"
        rubric, _ = await container.rubrics.scoring_rubric(child["communicationRubric"])
        assert rubric["title"] == "v2"
        await container.shutdown()

    run(_run)


def test_a_clip_child_rescored_on_its_own_takes_the_recordings_inputs_for_the_redone_branch_only(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        v1, _ = await _recording_moved_on(container)

        await container.session_maintenance.rescore_session("child-a", CONTENT)

        child = await container.sessions.read("child-a")
        assert child["files"]["caseStudy"]["fileName"] == "new.pdf"
        # Communication is kept, so its sheet stays beside the rubric it was marked against.
        assert child["communicationRubric"]["versionId"] == v1["id"]
        await container.shutdown()

    run(_run)


def test_rerunning_a_clip_child_takes_the_recordings_inputs(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        _, v2 = await _recording_moved_on(container)
        video = tmp_path / "clip.mp4"
        video.write_bytes(b"\x00")
        await container.sessions.update(
            "child-a", lambda s: s["files"].__setitem__("video", {"fileName": "clip.mp4", "absolutePath": str(video)}),
        )

        await container.session_maintenance.rerun_session("child-a")

        child = await container.sessions.read("child-a")
        assert child["communicationRubric"]["versionId"] == v2["id"]
        assert child["files"]["caseStudy"]["fileName"] == "new.pdf"
        await container.shutdown()

    run(_run)


def test_a_case_study_swap_on_the_recording_reaches_a_rescored_clip(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        await _long_recording(container, ["a"])
        old_pdf = tmp_path / "old.pdf"
        old_pdf.write_bytes(b"%PDF-1.4 old")
        old_meta = {"originalName": "old.pdf", "absolutePath": str(old_pdf)}
        await container.sessions.update("parent", lambda s: s.setdefault("files", {}).__setitem__("caseStudy", dict(old_meta)))
        await _child(container, "a", files={"video": {"fileName": "c.mp4"}, "caseStudy": dict(old_meta)})
        upload = UploadFile(
            io.BytesIO(b"%PDF-1.4 the right case study"),
            filename="right.pdf",
            headers=Headers({"content-type": "application/pdf"}),
        )
        swapped = await container.case_study.replace("parent", upload)

        await container.session_maintenance.rescore_clips("parent", CONTENT)

        child = await container.sessions.read("child-a")
        assert child["files"]["caseStudy"]["absolutePath"] == swapped["files"]["caseStudy"]["absolutePath"]
        assert "storageRef" not in child["files"]["caseStudy"]  # the child never owns the object
        await container.shutdown()

    run(_run)


def test_a_standalone_session_can_be_re_pinned_by_its_rescore(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        v1, v2 = await _two_versions(container)
        await _scored_session(container, "s1", communicationRubric=communication_rubric_choice(v1))

        await container.session_maintenance.rescore_session(
            "s1", COMMUNICATION, communication_rubric_version_id=v2["id"],
        )

        session = await container.sessions.read("s1")
        assert session["communicationRubric"]["versionId"] == v2["id"]
        assert session["communicationRubric"].get("changedAt")
        rubric, _ = await container.rubrics.scoring_rubric(session["communicationRubric"])
        assert rubric["title"] == "v2"
        await container.shutdown()

    run(_run)


def test_without_a_version_a_standalone_session_keeps_its_pin(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        v1, _ = await _two_versions(container)
        await _scored_session(container, "s1", communicationRubric=communication_rubric_choice(v1))

        await container.session_maintenance.rescore_session("s1", COMMUNICATION)

        assert (await container.sessions.read("s1"))["communicationRubric"]["versionId"] == v1["id"]
        await container.shutdown()

    run(_run)


def test_a_named_version_wins_over_the_recordings_choice_for_every_clip(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        v1, _ = await _recording_moved_on(container)

        await container.session_maintenance.rescore_clips(
            "parent", COMMUNICATION, communication_rubric_version_id=v1["id"],
        )

        assert (await container.sessions.read("child-a"))["communicationRubric"]["versionId"] == v1["id"]
        await container.shutdown()

    run(_run)


def test_an_unknown_version_is_404_and_admits_nothing(tmp_path) -> None:
    async def _run() -> None:
        container = await _container(tmp_path)
        v1, _ = await _two_versions(container)
        await _scored_session(container, "s1", communicationRubric=communication_rubric_choice(v1))
        await _recording_moved_on_without_versions(container)

        for call in (
            lambda: container.session_maintenance.rescore_session(
                "s1", COMMUNICATION, communication_rubric_version_id="no-such-version",
            ),
            lambda: container.session_maintenance.rescore_clips(
                "parent", COMMUNICATION, communication_rubric_version_id="no-such-version",
            ),
        ):
            try:
                await call()
            except AppError as error:
                assert error.status_code == 404
            else:  # pragma: no cover - the assertion is the point
                raise AssertionError("an unknown version was accepted")

        assert (await container.sessions.read("s1"))["status"] == "completed"
        assert (await container.sessions.read("child-a"))["status"] == "completed"
        await container.shutdown()

    run(_run)


async def _recording_moved_on_without_versions(container) -> None:
    await _long_recording(container, ["a"])
    await _child(container, "a")


def test_the_route_takes_the_version_and_validates_it(tmp_path) -> None:
    client, headers = _admin_client(tmp_path)
    container = client.app.state.container
    holder: dict = {}

    async def _setup() -> None:
        await container.orm_database.initialize()
        _hold_jobs(container)
        v1, v2 = await _two_versions(container)
        holder["v2"] = v2
        await _scored_session(container, "s1", communicationRubric=communication_rubric_choice(v1))
        await _scored_session(container, "s2", communicationRubric=communication_rubric_choice(v1))

    asyncio.run(_setup())

    # A version only goes with the communication branch.
    content_only = client.post(
        "/api/sessions/s1/rescore",
        json={"branches": ["content"], "communicationRubricVersionId": holder["v2"]["id"]},
        headers=headers,
    )
    assert content_only.status_code == 400, content_only.text
    unknown = client.post(
        "/api/sessions/s1/rescore",
        json={"branches": ["communication"], "communicationRubricVersionId": "nope"},
        headers=headers,
    )
    assert unknown.status_code == 404, unknown.text
    accepted = client.post(
        "/api/sessions/s1/rescore",
        json={"branches": ["communication"], "communicationRubricVersionId": holder["v2"]["id"]},
        headers=headers,
    )
    assert accepted.status_code == 202, accepted.text
    assert accepted.json()["session"]["communicationRubric"]["versionId"] == holder["v2"]["id"]

    bulk = client.post(
        "/api/sessions/bulk",
        json={
            "action": "rescore",
            "sessionIds": ["s2"],
            "options": {"branches": ["communication"], "communicationRubricVersionId": holder["v2"]["id"]},
        },
        headers=headers,
    )
    assert bulk.status_code == 200, bulk.text
    assert bulk.json()["results"][0]["ok"], bulk.text
    stored = asyncio.run(container.sessions.read("s2"))
    assert stored["communicationRubric"]["versionId"] == holder["v2"]["id"]


@pytest.mark.parametrize(
    ("missing", "selected"),
    [(OutputKey.COMMUNICATION_SCORES, CONTENT), (OutputKey.SCORES, COMMUNICATION)],
)
def test_a_branch_with_no_sheet_takes_the_current_input_although_not_selected(tmp_path, missing, selected) -> None:
    """A run that failed part way left one branch unmarked; the re-score fills it
    in, so it must not be marked against the input the recording has replaced."""

    async def _run() -> None:
        container = await _container(tmp_path)
        _, v2 = await _recording_moved_on(container)

        def fail_one_branch(session):
            session["outputs"].pop(missing, None)
            session["status"] = "failed"

        await container.sessions.update("child-a", fail_one_branch)

        await container.session_maintenance.rescore_session("child-a", selected)

        child = await container.sessions.read("child-a")
        assert child["communicationRubric"]["versionId"] == v2["id"]
        assert child["files"]["caseStudy"]["fileName"] == "new.pdf"
        await container.shutdown()

    run(_run)
