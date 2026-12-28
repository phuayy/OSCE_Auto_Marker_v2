"""A clip child counts only while its recording's clip list still holds its clip.

Splitting a recording again gives it new clips; assessing those creates new
child sessions, and the children of the earlier split are kept. Every reader of
marks used to count both, so one student was in the analytics rows, the
exports, the mark sheet and the cohort summary twice.

One recording is seeded with every kind of child, and each reader is asked who
it counts. PostgreSQL runs when ``OSCE_TEST_POSTGRES_URL`` names a disposable
database, because the rule reads a JSON array and each database has its own way.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook

from app.core.exceptions import AppError
from app.domain.results_export import ExportLayout, ResultsExportFilter
from app.domain.sessions import is_superseded_clip
from app.services import assessment_service
from app.services.container import AppContainer
from tests.test_last_admin_race import _api_process, _postgres_url


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite:///{(tmp_path / 'superseded.sqlite3').as_posix()}"


BACKENDS = [pytest.param(_sqlite_url, id="sqlite"), pytest.param(_postgres_url, id="postgresql")]

CONTENT = {
    "criteria": [{"label": "Washes hands", "value": "Yes"}, {"label": "Asks name", "value": "No"}],
    "scoring_summary": {"total_criteria": 2, "yes_count": 1, "no_count": 1, "pass_fail": "Pass"},
}
COMMUNICATION = {
    "criteria": [{"id": 1, "label": "Greets", "score_label": "All", "points": 3}],
    "scoring_scale": {"All": 3, "Most": 2, "Some": 1, "None": 0},
    "scoring_summary": {"total_criteria": 1, "total_score": 3, "max_score": 3, "pass_threshold": 2, "pass_fail": "Pass"},
}


async def _score(app: AppContainer, tmp_path: Path, session_id: str, **fields: Any) -> None:
    """A finished, marked session, recorded the way the pipeline records it."""
    outputs = {}
    for key, sheet in (("scores", CONTENT), ("communicationScores", COMMUNICATION)):
        path = tmp_path / f"{session_id}-{key}.json"
        path.write_text(json.dumps(sheet))
        outputs[key] = {"absolutePath": str(path), "fileName": path.name}
    session = {"id": session_id, "name": session_id, "status": "completed", "outputs": outputs, **fields}
    await app.sessions.write(session)
    await app.assessments.record_session_results(session)


async def _recording(app: AppContainer, recording_id: str, outputs: Any) -> None:
    await app.sessions.write(
        {"id": recording_id, "name": recording_id, "status": "cropped", "workflow": "long", "outputs": outputs}
    )


def _child_of(recording_id: str, clip_id: Any = None) -> dict[str, Any]:
    source = {"label": "Clip", "workflow": "long"}
    return {"parentSessionId": recording_id, "clipSource": source if clip_id is None else {**source, "clipId": clip_id}}


async def _csv(app: AppContainer, layout: ExportLayout, **selection: Any) -> list[dict[str, str]]:
    stream = await app.assessments.open_results_export(ResultsExportFilter(**selection), layout)
    text = "".join([chunk async for chunk in stream])
    return list(csv.DictReader(io.StringIO(text.removeprefix("\ufeff"), newline="")))


async def _counted(app: AppContainer) -> dict[str, list[str]]:
    """Whose marks each cross-session reader counts."""
    return {
        "analytics": sorted({row["sessionId"] for row in await app.assessments.list_result_rows()}),
        "long": sorted({row["Scored session id"] for row in await _csv(app, ExportLayout.LONG)}),
        "wide": sorted({row["Scored session id"] for row in await _csv(app, ExportLayout.WIDE)}),
    }


async def _cohort(app: AppContainer, recording_id: str) -> tuple[list[str], int, int]:
    summary = await app.clips.clip_summaries(recording_id)
    return (
        sorted(row["sessionId"] for row in summary["summaries"]), summary["assessedCount"], summary["totalChildSessions"],
    )


def _run(tmp_path: Path, url: Callable[[Path], str], scenario: Callable[[AppContainer], Awaitable[None]]) -> None:
    async def run() -> None:
        app = _api_process(tmp_path, url(tmp_path))
        await app.orm_database.initialize()
        try:
            await scenario(app)
        finally:
            await app.orm_database.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("url", BACKENDS)
def test_only_the_current_split_is_counted(tmp_path, monkeypatch, url) -> None:
    async def scenario(app: AppContainer) -> None:
        clips = [
            {"id": "new-1", "kind": "session"},
            {"id": "new-2", "kind": "session", "revision": 3},  # re-cropped since: same clip
            {"id": 7, "kind": "session"},
        ]
        await _recording(app, "rec", {"videoClips": clips})
        for name, clip_id in (
            ("old-ana", "old-1"), ("old-ben", "old-2"), ("new-ana", "new-1"), ("new-ben", "new-2"), ("numeric", "7"),
        ):
            await _score(app, tmp_path, name, **_child_of("rec", clip_id))
        await _score(app, tmp_path, "unplaced", **_child_of("rec"))  # written before children named their clip
        await _score(app, tmp_path, "standalone")
        await _score(app, tmp_path, "orphan", **_child_of("deleted-recording", "old-1"))

        in_recording = ["new-ana", "new-ben", "numeric", "unplaced"]
        everyone = sorted([*in_recording, "standalone", "orphan"])
        assert await _counted(app) == {"analytics": everyone, "long": everyone, "wide": everyone}
        assert await _cohort(app, "rec") == (in_recording, 4, 4)
        # A selection naming the superseded session is no way around the rule.
        assert await _csv(app, ExportLayout.LONG, session_ids=("old-ana",)) == []

        workbook = load_workbook(
            io.BytesIO(await app.assessments.export_mark_sheet(ResultsExportFilter(root_session_ids=("rec",))))
        )
        headings = [cell.value for row in workbook.worksheets[0].iter_rows() for cell in row]
        assert [text for text in headings if isinstance(text, str) and " of " in text and len(text) < 8] == [
            "1 of 4", "2 of 4", "3 of 4", "4 of 4",
        ]

        # The limit is asked of the rows that are exported: three criteria each.
        monkeypatch.setattr(assessment_service, "MAX_EXPORT_ROWS", 3 * len(in_recording))
        assert len(await _csv(app, ExportLayout.LONG, root_session_ids=("rec",))) == 3 * len(in_recording)
        monkeypatch.setattr(assessment_service, "MAX_EXPORT_ROWS", 3 * len(in_recording) - 1)
        with pytest.raises(AppError, match="Narrow the filter"):
            await _csv(app, ExportLayout.LONG, root_session_ids=("rec",))

    _run(tmp_path, url, scenario)


@pytest.mark.parametrize("url", BACKENDS)
@pytest.mark.parametrize(
    "outputs",
    [{}, {"videoClips": None}, {"videoClips": []}, {"videoClips": "lost"}, {"videoClips": [{"id": None}, {"id": ""}]}],
    ids=["no-list", "null", "empty", "not-a-list", "no-ids"],
)
def test_a_recording_with_no_clip_list_keeps_its_students(tmp_path, url, outputs) -> None:
    """There is no current split to have replaced them, so nobody vanishes."""

    async def scenario(app: AppContainer) -> None:
        await _recording(app, "rec", outputs)
        await _score(app, tmp_path, "ana", **_child_of("rec", "clip-1"))
        assert await _counted(app) == {"analytics": ["ana"], "long": ["ana"], "wide": ["ana"]}
        assert await _cohort(app, "rec") == (["ana"], 1, 1)

    _run(tmp_path, url, scenario)


@pytest.mark.parametrize(
    ("clip_source", "clips", "superseded"),
    [
        ({"clipId": "a"}, [{"id": "a"}], False),
        ({"clipId": "a"}, [{"id": "b"}], True),
        ({"clipId": "7"}, [{"id": 7}], False),
        ({"clipId": "a"}, [], False),
        ({"clipId": "a"}, [{"label": "no id"}, "lost"], False),
        ({"clipId": ""}, [{"id": "b"}], False),
        ({}, [{"id": "b"}], False),
        (None, [{"id": "b"}], False),
    ],
)
def test_the_rule(clip_source: Any, clips: list[Any], superseded: bool) -> None:
    assert is_superseded_clip({"clipSource": clip_source}, {"outputs": {"videoClips": clips}}) is superseded
