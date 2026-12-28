"""The per-criterion CSV dates a recording by the reader's local day when the
request names a time zone, and by the UTC day when it does not."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.api.routes import analytics
from app.database.orm import OrmDatabase
from tests.test_results_export import add_recording, add_result, column, crit, parse
from tests.test_routes import build_test_client

# (recording, created in UTC): an early exam in UTC+8, and the instants either
# side of midnight where the offset has just changed or has half an hour in it.
RECORDINGS = {
    "early": "2026-11-19 23:30:00",
    "ny-winter": "2026-11-02 04:59:59",
    "ny-summer": "2026-10-31 04:00:00",
    "india-before": "2026-01-10 18:29:59",
    "india-after": "2026-01-10 18:30:00",
}


async def _seed(db: OrmDatabase) -> None:
    for recording, created in RECORDINGS.items():
        await add_recording(db, recording, recording, created)
        await add_result(db, assessment_id=recording, student="Ann", result_type="content", created=created,
                         session_name=recording, total=1, maximum=1, criteria=[crit("Greets", 1)])


@pytest.fixture
def client(tmp_path):
    test_client = build_test_client(tmp_path)
    test_client.app.include_router(analytics.router, prefix="/api")
    asyncio.run(_seed(test_client.app.state.container.orm_database))
    token = test_client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    test_client.headers["Authorization"] = f"Bearer {token}"
    return test_client


def _dates(client, layout: str, zone: str | None) -> dict[str, str]:
    params: dict[str, Any] = {"format": layout} | ({} if zone is None else {"timeZone": zone})
    response = client.get("/api/analytics/export", params=params)
    assert response.status_code == 200, response.text
    table = parse(response.text)
    return dict(zip(column(table, "Recording"), column(table, "Recording date"), strict=True))


@pytest.mark.parametrize("layout", ["long", "wide"])
def test_the_recording_date_is_the_day_in_the_named_zone(client, layout: str) -> None:
    utc = {name: created[:10] for name, created in RECORDINGS.items()}
    assert _dates(client, layout, None) == utc
    assert _dates(client, layout, "UTC") == utc
    assert _dates(client, layout, "Asia/Kuala_Lumpur")["early"] == "2026-11-20"
    new_york = _dates(client, layout, "America/New_York")
    # 00:00 on 31 Oct at UTC-4; 23:59:59 on 1 Nov at UTC-5, after the clocks went back.
    assert (new_york["ny-summer"], new_york["ny-winter"]) == ("2026-10-31", "2026-11-01")
    # A browser on GMT, or on a clock set by offset, names its zone by the offset.
    for zone in ("Asia/Kolkata", "+05:30"):
        india = _dates(client, layout, zone)
        assert (india["india-before"], india["india-after"]) == ("2026-01-10", "2026-01-11")
    assert _dates(client, layout, "+00:00") == utc
    assert _dates(client, layout, "+14:00")["early"] == "2026-11-20"
    assert _dates(client, layout, "-12:00")["india-after"] == "2026-01-10"


@pytest.mark.parametrize("layout", ["long", "wide", "xlsx"])
def test_the_file_name_carries_the_day_in_the_named_zone(client, layout: str) -> None:
    # 26 hours apart, so at any moment at least one of the two is not the UTC day.
    for zone in ("Pacific/Kiritimati", "Etc/GMT+12"):
        before = datetime.now(ZoneInfo(zone)).date().isoformat()
        response = client.get("/api/analytics/export", params={"format": layout, "timeZone": zone})
        after = datetime.now(ZoneInfo(zone)).date().isoformat()
        disposition = response.headers["content-disposition"]
        assert before in disposition or after in disposition, disposition


def test_an_unknown_zone_is_a_422(client) -> None:
    for zone in (
        "", " ", "Mars/Olympus", "Asia", "../UTC", "/etc/passwd", "C:\\Windows", "Asia/Kuala_Lumpur\x00", "zone.tab",
        "tzdata.zi", "__init__.py", "x" * 5000, "吉隆坡", ".",
        "+14:01", "-12:01", "+99:00", "+08:60", "+8:00", "+08", "08:00", "+08:00\n", "+٠٨:٠٠",
    ):
        response = client.get("/api/analytics/export", params={"timeZone": zone})
        assert response.status_code == 422, (zone, response.text[:200])
        assert "timeZone" in response.json()["error"]
