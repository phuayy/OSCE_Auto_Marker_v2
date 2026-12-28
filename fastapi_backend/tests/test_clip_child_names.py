"""A clip child's name always carries its clip's label.

``"<recording> - <label>"`` used to be cut from the end at 80 characters, so
under a long recording name the label went first: "Student 10" was stored as
"Student 2", valid recording names were refused because the cut names met, and
no later rename reached the children.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.engine import make_url

from app.core.exceptions import SessionNameConflictError
from app.domain.session_names import (
    SESSION_NAME_MAX_LENGTH,
    clip_child_move,
    clip_child_name,
    normalize_session_name,
    session_name_key,
)
from app.database.models import SessionRecord
from tests.test_last_admin_race import BACKENDS, _api_process, _postgres_url
from tests.test_routes import build_test_client
from tests.test_session_rename_cascade import _names, _repo, _seed_assessment
from tests.test_user_admin import _headers, _token


def _long(length: int, start: str = "Constipation station ") -> str:
    return (start + "y" * SESSION_NAME_MAX_LENGTH)[:length]


@pytest.fixture
def world(tmp_path):
    client = build_test_client(tmp_path, local_job_auto_start=False)
    headers = _headers(_token(client))
    container = client.app.state.container
    media = tmp_path / "v.mp4"
    media.write_bytes(b"x")
    pdf = tmp_path / "c.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF")

    class World:
        def __init__(self) -> None:
            self.container = container

        def recording(self, session_id: str, name: str, labels: list[str], assess: int | None = None) -> None:
            clips = [
                {"id": f"{session_id}-{i}", "label": label, "start": i, "end": i + 1, "kind": "session",
                 "absolutePath": str(media), "fileName": f"{i}.mp4", "exportIndex": i, "planId": "p"}
                for i, label in enumerate(labels)
            ]
            asyncio.run(container.sessions.write({
                "id": session_id, "name": name, "status": "cropped", "workflow": "long",
                "outputs": {"videoClips": clips},
                "files": {"video": {"absolutePath": str(media)}, "caseStudy": {"absolutePath": str(pdf)}},
            }))
            if clips[:assess]:
                self.assess(session_id, [c["id"] for c in clips[:assess]])

        def assess(self, session_id: str, clip_ids: list[str]) -> None:
            answer = client.post(
                f"/api/sessions/{session_id}/clips/assess", headers=headers, json={"clipIds": clip_ids},
            )
            assert answer.json()["failed"] == 0, answer.text

        def rename(self, session_id: str, name: str):
            return client.patch(f"/api/sessions/{session_id}/name", headers=headers, json={"name": name})

        def relabel(self, clip_id: str, label: str) -> None:
            session_id = clip_id.rsplit("-", 1)[0]
            answer = client.patch(
                f"/api/sessions/{session_id}/clips/{clip_id}", headers=headers, json={"label": label},
            )
            assert answer.status_code == 200, answer.text

        def _rows(self, session_id: str) -> list[dict[str, Any]]:
            return client.get(f"/api/sessions?parentSessionId={session_id}", headers=headers).json()["sessions"]

        def children(self, session_id: str) -> dict[str, str]:
            return {row["clipSource"]["clipId"]: row["name"] for row in self._rows(session_id)}

        def child_ids(self, session_id: str) -> dict[str, str]:
            return {row["clipSource"]["clipId"]: row["id"] for row in self._rows(session_id)}

    return World()


# --- through the routes ----------------------------------------------------------------


@pytest.mark.parametrize("length", [68, 69, 75, 78, 80])
def test_a_child_of_a_long_named_recording_is_named_after_its_own_student(world, length) -> None:
    world.recording("r", _long(length), ["Student 1", "Student 10"])
    names = world.children("r")
    assert names["r-0"].endswith(" - Student 1")
    assert names["r-1"].endswith(" - Student 10")
    assert max(len(name) for name in names.values()) == SESSION_NAME_MAX_LENGTH


def test_a_recording_takes_any_valid_name_and_its_children_follow_there_and_back(world) -> None:
    world.recording("r", "Exam", ["Student 1", "Student 2", "Student 3"])
    first = world.children("r")
    for length in (69, 75, 80, 78):
        answer = world.rename("r", _long(length))
        assert answer.status_code == 200, answer.text
        assert [name.rsplit(" - ", 1)[1] for _, name in sorted(world.children("r").items())] == [
            "Student 1", "Student 2", "Student 3",
        ]
    assert world.rename("r", "Exam").status_code == 200
    assert world.children("r") == first


def test_a_relabelled_clip_carries_its_child_under_a_long_name(world) -> None:
    world.recording("r", _long(72), ["Student 1", "Student 2"])
    world.relabel("r-1", "Benedict")
    assert world.children("r")["r-1"] == clip_child_name(_long(72), "Benedict")
    assert world.children("r")["r-0"].endswith(" - Student 1")


def test_two_recordings_that_differ_only_past_the_cut_do_not_refuse_each_other(world) -> None:
    """The user cannot see, or do anything about, two shortened names meeting."""
    world.recording("a", _long(74) + " run 1", ["Student 1"])
    world.recording("b", "Exam", ["Student 1", "Student 2"])
    assert world.rename("b", _long(74) + " run 2").status_code == 200
    assert world.children("b")["b-0"].endswith(" - Student 1 2")
    assert world.children("b")["b-1"].endswith(" - Student 2")
    # The number came from the shortening, so it goes with it.
    assert world.rename("b", "Exam").status_code == 200
    assert world.children("b") == {"b-0": "Exam - Student 1", "b-1": "Exam - Student 2"}


def test_clips_with_one_label_keep_their_numbers_through_a_long_name(world) -> None:
    world.recording("r", "Exam", ["Retake", "Retake", "Retake"])
    first = world.children("r")
    assert sorted(first.values()) == ["Exam - Retake", "Exam - Retake 2", "Exam - Retake 3"]
    for name in (_long(80), _long(79, "Asthma "), "Exam"):
        assert world.rename("r", name).status_code == 200
    assert world.children("r") == first


# --- a relabelled clip's child never states another student ---------------------------------


def _stated(world, session_id: str, recording: str) -> dict[str, str]:
    """Each child's name without the recording, by clip."""
    return {clip: name.removeprefix(f"{recording} - ") for clip, name in world.children(session_id).items()}


def test_swapped_labels_do_not_leave_each_child_under_the_other_students_name(world) -> None:
    world.recording("r", "Exam", ["Student 1", "Student 2"])
    world.relabel("r-0", "Student 2")
    world.relabel("r-1", "Student 1")
    assert _stated(world, "r", "Exam") == {"r-0": "Student 2 2", "r-1": "Student 1"}
    assert world.rename("r", "Quiz").status_code == 200
    assert _stated(world, "r", "Quiz") == {"r-0": "Student 2 2", "r-1": "Student 1"}
    # Swapped back, the number goes as soon as the plain name is free.
    world.relabel("r-1", "Student 2")
    world.relabel("r-0", "Student 1")
    assert _stated(world, "r", "Quiz") == {"r-0": "Student 1", "r-1": "Student 2"}


def test_a_clip_assessed_after_a_swap_is_named_by_its_new_label(world) -> None:
    world.recording("r", "Exam", ["Ann", "Ben"], assess=1)
    world.relabel("r-0", "Ben")
    world.relabel("r-1", "Ann")
    world.assess("r", ["r-1"])
    assert _stated(world, "r", "Exam") == {"r-0": "Ben", "r-1": "Ann"}


def test_a_three_way_rotation_follows_every_label(world) -> None:
    world.recording("r", "Exam", ["Ann", "Ben", "Cat"])
    for clip, label in (("r-0", "Ben"), ("r-1", "Cat"), ("r-2", "Ann")):
        world.relabel(clip, label)
    assert _stated(world, "r", "Exam") == {"r-0": "Ben 2", "r-1": "Cat 2", "r-2": "Ann"}


def test_a_relabel_meets_an_unrelated_session_or_a_hand_given_name(world) -> None:
    world.recording("r", "Exam", ["Ann", "Ben"])
    world.recording("x", "Other", ["Zed"])
    child = world.child_ids("x")["x-0"]
    assert world.rename(child, "exam - cat").status_code == 200
    assert world.rename(world.child_ids("r")["r-1"], "Ben (resit)").status_code == 200
    world.relabel("r-0", "Cat")
    world.relabel("r-1", "Ann")
    assert world.children("r") == {"r-0": "Exam - Cat 2", "r-1": "Ben (resit)"}
    # A name somebody types is still refused, not numbered.
    assert world.rename(child, "Exam - Cat 2").status_code == 409


def test_a_number_never_spells_another_clips_label(world) -> None:
    """The second "Retake" of a recording that also has a clip called "Retake 2"."""
    world.recording("r", "Exam", ["Retake", "Retake", "Retake 2"])
    assert _stated(world, "r", "Exam") == {"r-0": "Retake", "r-1": "Retake 3", "r-2": "Retake 2"}
    world.recording("s", "Quiz", ["Ann", "Ben", "Retake 2"], assess=2)
    world.relabel("s-0", "Retake")
    world.relabel("s-1", "Retake")
    assert _stated(world, "s", "Quiz") == {"s-0": "Retake", "s-1": "Retake 3"}


def test_a_child_an_earlier_version_left_under_its_old_label_follows_the_next_relabel(tmp_path) -> None:
    # Swapped when a taken name still meant "keep the old one".
    clips = [("Ann", "Ben", "Exam - Ann"), ("Ben", "Ann", "Exam - Ben")]

    async def act(repo) -> None:
        await _relabel(repo, 0, "Ben")  # the same label saved again
        await _relabel(repo, 1, "Cat")

    assert _run_legacy(tmp_path, "Exam", clips, act) == {"k0": "Exam - Ben", "k1": "Exam - Cat"}


def test_a_relabel_that_loses_the_name_to_another_writer_tries_the_next_number(world, monkeypatch) -> None:
    """PostgreSQL can give the name away between the check and the write."""
    world.recording("r", "Exam", ["Ann", "Ben"])
    repository = world.container.sessions.repository
    apply, lost = repository._apply_name_change, []

    async def lose_once(db, session_id, old, new, clip_source=None) -> None:
        if not lost:
            lost.append(new)
            raise SessionNameConflictError(new)
        await apply(db, session_id, old, new, clip_source)

    monkeypatch.setattr(repository, "_apply_name_change", lose_once)
    world.relabel("r-0", "Cat")
    assert (lost, _stated(world, "r", "Exam")["r-0"]) == (["Exam - Cat"], "Cat")


# --- names earlier versions stored ------------------------------------------------------


async def _legacy(repo, db, parent: str, clips: list[tuple[str, str, str]]) -> None:
    """``clips``: (label when assessed, label now, child name on disk)."""
    await repo.write({
        "id": "p", "name": parent, "workflow": "long",
        "outputs": {"videoClips": [{"id": f"c{i}", "label": now} for i, (_, now, _) in enumerate(clips)]},
    })
    for i, (then, _now, name) in enumerate(clips):
        await repo.write({
            "id": f"k{i}", "name": name, "parentSessionId": "p", "clipSource": {"clipId": f"c{i}", "label": then},
        })
        await _seed_assessment(db, f"k{i}", name)


async def _relabel(repo, clip: int, label: str) -> None:
    """What ``ClipService.rename_clip`` does: the label is stored, then followed."""
    recording = await repo.read("p")
    stored = recording["outputs"]["videoClips"][clip]
    old, stored["label"] = stored["label"], label
    await repo.write(recording)
    await repo.rename_clip_children("p", old)


def _run_legacy(tmp_path, parent: str, clips: list[tuple[str, str, str]], act) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        tmp_path.mkdir(exist_ok=True)
        repo, db = await _repo(tmp_path)
        try:
            await _legacy(repo, db, parent, clips)
            await act(repo)
            state = await _names(db)
            children = {sid: name for sid, name in state["sessions"].items() if sid != "p"}
            assert state["assessments"] == children and state["students"] == children
            return children
        finally:
            await db.engine.dispose()

    return asyncio.run(run())


@pytest.mark.parametrize(("length", "stored"), [
    (68, [" - Student 1", " - Student 2"]),
    (70, [" - Student", " - Stude 2"]),
    (78, [" -", " 2"]),
])
def test_a_rename_restores_the_labels_an_earlier_version_cut_off(tmp_path, length, stored) -> None:
    parent = _long(length)
    names = [parent + stored[0], (parent + stored[1])[:80]]
    children = _run_legacy(
        tmp_path, parent, [("Student 1", "Student 1", names[0]), ("Student 10", "Student 10", names[1])],
        lambda repo: repo.rename("p", "Short"),
    )
    assert children == {"k0": "Short - Student 1", "k1": "Short - Student 10"}


def test_a_child_whose_relabel_was_lost_takes_the_clips_current_label(tmp_path) -> None:
    parent = _long(70)
    clips = [("Student 1", "Benedict", parent + " - Student"), ("Student 2", "Student 2", parent + " - Stude 2")]
    relabelled = _run_legacy(tmp_path / "a", parent, clips, lambda repo: _relabel(repo, 0, "Zed"))
    assert relabelled["k0"] == clip_child_name(parent, "Zed")
    renamed = _run_legacy(tmp_path / "b", parent, clips, lambda repo: repo.rename("p", "Short"))
    assert renamed == {"k0": "Short - Benedict", "k1": "Short - Student 2"}


def test_a_child_renamed_by_hand_is_left_alone(tmp_path) -> None:
    parent = _long(76)
    clips = [
        ("Student 1", "Student 1", "Bob (resit)"),
        ("Student 2", "Student 2", _long(40) + " - Bob"),
        ("Student 3", "Student 3", "Another exam - Student 3"),
    ]

    async def act(repo) -> None:
        await repo.rename("p", "Short")
        for i in range(3):
            await _relabel(repo, i, "Zed")

    assert list(_run_legacy(tmp_path, parent, clips, act).values()) == [name for _, _, name in clips]


# --- the rule itself --------------------------------------------------------------------


@pytest.mark.parametrize("label", ["Student 1", "L" * 76, "L" * 77, "L" * 80, "e\u0301" * 40, "\U0001F600" * 30, " a  b "])
@pytest.mark.parametrize("number", [1, 2, 50])
def test_the_label_and_number_survive_and_the_name_is_a_valid_one(label, number) -> None:
    name = clip_child_name("Straße " + "x\u0302" * 60, label, number)
    tail = f" {number}" if number > 1 else ""
    assert name == normalize_session_name(name)
    assert name.endswith(normalize_session_name(label)[: SESSION_NAME_MAX_LENGTH - len(tail)] + tail)
    assert len(session_name_key("\u0390" * 80)) <= 512  # the column, at casefold's worst growth


def test_a_label_ending_in_a_number_is_not_read_as_a_number() -> None:
    def move(label: str, new_parent: str, now: str):
        return clip_child_move("P - Student 2", "P", new_parent, {"clipId": "c", "label": label}, {"c": now})

    assert move("Student 2", "Q", "Student 2").names == ["Q - Student 2"]
    assert (move("Student", "Q", "Student").number, move("Student", "Q", "Student").names) == (2, ["Q - Student 2"])
    assert move("Student 2", "P", "Student 3").names[0] == "P - Student 3"
    assert move("Student 2", "P", "Student 2") is None


def test_a_recording_with_a_dash_in_its_name_is_cut_not_its_label() -> None:
    parent = "Mon - " + "x" * 70
    name = clip_child_name(parent, "Alice")
    # Without the clip's label (its split was replaced), only the name can say.
    assert clip_child_move(name, parent, "Tue", {}, {}).names == ["Tue - Alice"]


# --- whether a name is automatic is recorded, not guessed ----------------------------------


def _as_an_earlier_version_left_it(world, names: dict[str, str]) -> None:
    """Put ``names`` (by clip) on the children, without this version's record."""
    async def act() -> None:
        repository = world.container.sessions.repository
        for clip, session_id in world.child_ids("r").items():
            await repository.update_name(session_id, (await repository.read(session_id))["name"], f"tmp {clip}")
        for clip, session_id in world.child_ids("r").items():
            await repository.update_name(session_id, f"tmp {clip}", names[clip])
            await world.container.sessions.update(
                session_id, lambda s: (s["clipSource"].pop("autoLabel", None), s.__setitem__("status", "completed")) and None,
            )

    asyncio.run(act())


def _set_labels(world, labels: list[str]) -> None:
    def mutate(session) -> None:
        for clip, label in zip(session["outputs"]["videoClips"], labels):
            clip["label"] = label

    asyncio.run(world.container.sessions.update("r", mutate))


@pytest.mark.parametrize("repair", ["save the same label", "relabel", "rename the recording", "assess"])
def test_a_swap_an_earlier_version_left_behind_is_repaired(world, monkeypatch, repair) -> None:
    """Typed Ann and Ben over "Student 1" and "2", then swapped: neither name
    says a label its own child ever recorded."""
    world.recording("r", "Exam", ["Student 1", "Student 2"])
    _as_an_earlier_version_left_it(world, {"r-0": "Exam - Ann", "r-1": "Exam - Ben"})
    _set_labels(world, ["Ben", "Ann"])
    if repair == "save the same label":
        world.relabel("r-0", "Ben")
        expected = {"r-0": "Exam - Ben", "r-1": "Exam - Ann"}
    elif repair == "relabel":
        world.relabel("r-0", "Benjamin")
        expected = {"r-0": "Exam - Benjamin", "r-1": "Exam - Ann"}
    elif repair == "rename the recording":
        assert world.rename("r", "Quiz").status_code == 200
        expected = {"r-0": "Quiz - Ben", "r-1": "Quiz - Ann"}
    else:
        _no_jobs(world, monkeypatch)
        world.assess("r", ["r-0"])
        expected = {"r-0": "Exam - Ben", "r-1": "Exam - Ann"}
    assert world.children("r") == expected


def _no_jobs(world, monkeypatch) -> None:
    async def none(*_args, **_kwargs):
        return None

    monkeypatch.setattr(world.container.jobs, "ensure_session_unoccupied", none)


def test_a_request_that_dies_after_storing_the_label_stores_neither(world, monkeypatch) -> None:
    world.recording("r", "Exam", ["Ann", "Ben"])
    repository = world.container.sessions.repository

    async def die(*_args, **_kwargs):
        raise RuntimeError("the process died here")

    with monkeypatch.context() as patched:
        patched.setattr(repository, "rename_clip_children", die)
        with pytest.raises(RuntimeError):
            asyncio.run(world.container.clips.rename_clip("r", "r-0", "Cat"))
    labels = [c["label"] for c in asyncio.run(world.container.sessions.read("r"))["outputs"]["videoClips"]]
    assert labels == ["Ann", "Ben"]
    assert world.children("r") == {"r-0": "Exam - Ann", "r-1": "Exam - Ben"}


def test_a_name_given_by_hand_stays_whatever_it_says(world, monkeypatch) -> None:
    world.recording("r", "Exam", ["Student 3", "Ben"])
    ids = world.child_ids("r")
    world.relabel("r-0", "Ann Lee")
    assert world.rename(ids["r-0"], "Exam - Student 3").status_code == 200  # its label when it was assessed
    assert world.rename(ids["r-1"], "Exam - Ann Lee").status_code == 200  # another clip's label
    by_hand = {"r-0": "Exam - Student 3", "r-1": "Exam - Ann Lee"}
    world.relabel("r-0", "Anne Lee")
    world.relabel("r-1", "Benjamin")
    assert world.children("r") == by_hand
    for session_id in ids.values():
        asyncio.run(world.container.sessions.update(session_id, lambda s: s.__setitem__("status", "completed")))
    _no_jobs(world, monkeypatch)
    world.assess("r", ["r-0", "r-1"])
    assert world.rename("r", "Quiz").status_code == 200
    world.relabel("r-0", "Cat")
    assert world.children("r") == by_hand


def test_typing_the_automatic_name_hands_it_back(world) -> None:
    world.recording("r", "Exam", ["Ann"])
    child = world.child_ids("r")["r-0"]
    assert world.rename(child, "Resit").status_code == 200
    assert world.rename(child, "Exam - Ann").status_code == 200
    world.relabel("r-0", "Ben")
    assert world.children("r") == {"r-0": "Exam - Ben"}


def test_typing_a_numbered_automatic_name_hands_it_back_too(world) -> None:
    world.recording("r", "Exam", ["Student", "Student", "Student 3"])
    ids = world.child_ids("r")
    for name in ("Bob", "Exam - Student 2"):
        assert world.rename(ids["r-1"], name).status_code == 200
    world.relabel("r-1", "Ann")
    assert world.children("r")["r-1"] == "Exam - Ann"
    # A number that spells another clip's label is never an automatic one.
    for clip, name in (("r-2", "Bob"), ("r-0", "Exam - Student 3")):
        assert world.rename(ids[clip], name).status_code == 200
    world.relabel("r-0", "Cat")
    assert world.children("r")["r-0"] == "Exam - Student 3"


@pytest.mark.parametrize("labels", [["B", "A - B"], ["A - B", "B"]])
def test_a_recording_is_not_refused_a_name_by_its_own_children(world, labels) -> None:
    world.recording("r", "Exam", labels)
    first = world.children("r")
    for name in ("Exam - A", "Exam", "Exam - B", "Exam"):  # the third is a child's own name
        answer = world.rename("r", name)
        assert answer.status_code == 200, answer.text
        assert list(sorted(world.children("r").items())) == [(f"r-{i}", f"{name} - {label}") for i, label in enumerate(labels)]
    assert world.children("r") == first


def test_a_real_collision_still_refuses_the_recording_and_changes_nothing(world) -> None:
    world.recording("r", "Exam", ["Ann", "Ben"])
    world.recording("x", "Quiz - Ben", [])
    before = world.children("r")
    answer = world.rename("r", "Quiz")
    assert answer.status_code == 409
    assert "Quiz - Ben" in answer.text
    assert world.children("r") == before
    assert asyncio.run(world.container.sessions.read("r"))["name"] == "Exam"


def test_a_relabel_while_the_child_is_being_created_still_names_it(world, monkeypatch) -> None:
    world.recording("r", "Exam", ["Ann"], assess=0)
    create = world.container.sessions.create_named

    async def relabelled_first(session, **kwargs) -> None:
        await world.container.clips.rename_clip("r", "r-0", "Cat")
        await create(session, **kwargs)

    monkeypatch.setattr(world.container.sessions, "create_named", relabelled_first)
    world.assess("r", ["r-0"])
    assert world.children("r") == {"r-0": "Exam - Cat"}


def test_past_the_last_number_a_child_still_says_its_label_and_blocks_nothing(world) -> None:
    world.recording("r", "Exam", ["Student"] * 51 + ["Ann"])
    ids = world.child_ids("r")
    world.relabel("r-51", "Student")
    assert world.children("r")["r-51"] == f"Exam - Student ({ids['r-51'][:8]})"
    assert world.rename("r", "Quiz").status_code == 200
    names = world.children("r")
    assert all(name.startswith("Quiz - Student") for name in names.values())
    odd = next(clip for clip, name in names.items() if "(" in name)
    world.relabel(odd, "Zed")
    assert world.children("r")[odd] == "Quiz - Zed"


# --- two processes over one database -------------------------------------------------------


@pytest.mark.parametrize("backend", BACKENDS)
def test_of_two_relabels_at_once_the_stored_label_names_every_copy(tmp_path, backend) -> None:
    url = backend(tmp_path) or f"sqlite:///{(tmp_path / 's.sqlite3').as_posix()}"

    async def run() -> None:
        one, two = _api_process(tmp_path, url), _api_process(tmp_path, url)
        try:
            await _recorded_child(one, "r")
            repository, arrived = one.sessions.repository, asyncio.Event()
            apply = repository._apply_name_change

            async def slow(*args) -> None:
                arrived.set()
                await asyncio.sleep(0.5)  # the other request gets as far as it can
                await apply(*args)

            repository._apply_name_change = slow
            first = asyncio.create_task(one.clips.rename_clip("r", "rc", "Ben"))
            await arrived.wait()
            await asyncio.gather(first, two.clips.rename_clip("r", "rc", "Cat"))
            assert (await one.sessions.read("r"))["outputs"]["videoClips"][0]["label"] == "Cat"
            state = await _names(one.orm_database)
            assert {kind: names["rk"] for kind, names in state.items()} == dict.fromkeys(state, "Exam r - Cat")
        finally:
            await one.orm_database.shutdown()
            await two.orm_database.shutdown()

    asyncio.run(run())


async def _recorded_child(container, rid: str) -> None:
    await container.sessions.write({
        "id": rid, "name": f"Exam {rid}", "workflow": "long",
        "outputs": {"videoClips": [{"id": f"{rid}c", "label": "Ann"}]},
    })
    await container.sessions.write({
        "id": f"{rid}k", "name": f"Exam {rid} - Ann", "parentSessionId": rid,
        "clipSource": {"clipId": f"{rid}c", "label": "Ann", "autoLabel": "Ann"},
    })
    await _seed_assessment(container.orm_database, f"{rid}k", f"Exam {rid} - Ann")


@pytest.mark.parametrize("action", ["rename", "relabel"])
def test_a_rename_does_not_deadlock_with_a_run_storing_a_childs_state(tmp_path, action) -> None:
    """The run holds the child's row and then needs the change counter; a rename
    that took the counter first and then wanted the child's row met it halfway."""
    url = _postgres_url(tmp_path)

    async def run() -> None:
        api = _api_process(tmp_path, url)
        try:
            await _recorded_child(api, "r")
            async with api.orm_database.session_factory() as step, step.begin():
                await step.execute(select(SessionRecord.id).where(SessionRecord.id == "rk").with_for_update())
                work = (
                    api.sessions.rename_session("r", "Quiz") if action == "rename"
                    else api.clips.rename_clip("r", "rc", "Ben")
                )
                task = asyncio.create_task(work)
                await asyncio.sleep(0.5)
                await step.execute(update(SessionRecord).where(SessionRecord.id == "rk").values(status="processing"))
            await task
            names = (await _names(api.orm_database))["sessions"]
            assert names["rk"] == ("Quiz - Ann" if action == "rename" else "Exam r - Ben")
        finally:
            await api.orm_database.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("backend", BACKENDS)
def test_created_at_is_utc_wherever_a_session_is_read(tmp_path, backend) -> None:
    """PostgreSQL answers in the server's own zone, which SQLite cannot show."""
    url = backend(tmp_path) or f"sqlite:///{(tmp_path / 's.sqlite3').as_posix()}"
    if url.startswith("postgresql"):
        options = make_url(url).query["options"]
        url = make_url(url).update_query_dict({"options": f"{options} -ctimezone=Asia/Singapore"}).render_as_string(False)

    async def run() -> None:
        api = _api_process(tmp_path, url)
        try:
            created = "2026-01-02T03:04:05Z"
            await api.sessions.write({"id": "p", "name": "P", "createdAt": created})
            await api.sessions.write({
                "id": "k", "name": "K", "createdAt": created, "parentSessionId": "p", "clipSource": {"clipId": "c"},
            })
            repository = api.sessions.repository
            seen = [
                (await repository.read("p"))["createdAt"],
                *(row["createdAt"] for row in await repository.read_index_projection()),
                *(row["createdAt"] for row in await repository.find_clip_children("p", "c")),
            ]
            assert seen == [created] * 4
        finally:
            await api.orm_database.shutdown()

    asyncio.run(run())
