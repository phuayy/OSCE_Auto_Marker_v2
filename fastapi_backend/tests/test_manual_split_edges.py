"""A separator at the edge of the recording never moves a name to another student (S17).

Labels and kinds are positional per segment. Separators at or outside the
recording's ends, and repeated ones, used to be dropped before the segments were
numbered, so dragging the first separator to the left edge gave each student the
footage of the next one.
"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

import pytest

from tests.test_routes import build_test_client

DURATION = 8.0
STUDENTS = ["Tan", "Lim", "Wong"]


@pytest.fixture
def split(tmp_path: Path, monkeypatch):
    client = build_test_client(tmp_path, local_job_auto_start=False)
    container = client.app.state.container
    video = tmp_path / "rec.mp4"
    video.write_bytes(b"video")
    session = {
        "id": "rec", "name": "rec", "status": "cropped", "workflow": "long", "outputs": {},
        "files": {"video": {"fileName": video.name, "absolutePath": str(video)}},
    }  # fmt: skip
    asyncio.run(container.sessions.write(copy.deepcopy(session)))

    async def duration(_path: Path) -> float:
        return DURATION

    monkeypatch.setattr(container.media, "get_video_duration_seconds", duration)
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    def post(body: dict[str, Any] | str) -> Any:
        sent = {"content": body} if isinstance(body, str) else {"json": body}
        return client.post("/api/sessions/rec/clips/manual", headers=headers, **sent)

    return post


def clips(response: Any) -> list[tuple[str, float, float]]:
    assert response.status_code == 202, response.json()
    return [(clip["label"], clip["start"], clip["end"]) for clip in response.json()["session"]["outputs"]["videoClips"]]


@pytest.mark.parametrize(
    ("boundaries", "expected"),
    [
        ([2.5, 5], [("Tan", 0, 2.5), ("Lim", 2.5, 5), ("Wong", 5, 8)]),
        ([0, 5], [("Lim", 0, 5), ("Wong", 5, 8)]),
        ([5, 0], [("Lim", 0, 5), ("Wong", 5, 8)]),
        ([5, 5], [("Tan", 0, 5), ("Wong", 5, 8)]),
        ([2.5, 8], [("Tan", 0, 2.5), ("Lim", 2.5, 8)]),
        # The browser's length of the recording can be a little more than ffprobe's.
        ([2.5, 8.04], [("Tan", 0, 2.5), ("Lim", 2.5, 8)]),
        ([8.04, 9], [("Tan", 0, 8)]),
    ],
)
def test_each_name_stays_on_the_segment_it_was_given(split, boundaries, expected) -> None:
    assert clips(split({"boundaries": boundaries, "labels": STUDENTS})) == expected


def test_kinds_stay_on_their_segments_too(split) -> None:
    response = split({
        "boundaries": [0, 4, 5],
        "labels": ["Intermission", "Tan", "Intermission", "Lim"],
        "kinds": ["intermission", "session", "intermission", "session"],
    })  # fmt: skip
    assert clips(response) == [("Tan", 0, 4), ("Intermission", 4, 5), ("Lim", 5, 8)]
    kinds = [clip["kind"] for clip in response.json()["session"]["outputs"]["videoClips"]]
    assert kinds == ["session", "intermission", "session"]


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity", "-1", '"abc"', "null"])
def test_a_separator_that_is_no_time_is_refused_not_skipped(split, bad) -> None:
    response = split('{"boundaries": [%s, 5], "labels": ["Tan", "Lim", "Wong"]}' % bad)
    assert response.status_code == 400
