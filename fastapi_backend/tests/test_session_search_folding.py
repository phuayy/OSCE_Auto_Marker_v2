"""``GET /api/sessions?q=`` folds case the way names are compared, in any script.

It used SQL ``lower()``, which folds only ASCII on SQLite (and on a PostgreSQL
database with the C locale), so typing a session's exact accented name found
nothing.
"""

from __future__ import annotations

import asyncio

import pytest

from tests.test_routes import build_test_client
from tests.test_user_admin import _headers, _token


@pytest.mark.parametrize(("name", "terms"), [
    ("Élodie Brûlé", ["Élodie Brûlé", "élodie", "BRÛLÉ", "E\u0301lodie", "Élodie   Brûlé"]),
    ("ПРИМЕР", ["ПРИМЕР", "пример"]),
    ("Straße 4", ["straße", "STRASSE"]),
    ("ΟΔΟΣ", ["ΟΔΟΣ", "οδος", "ΔΟΣ"]),
    ("50%_Å\\b", ["50%_å", "%_Å", "å\\B"]),
])
def test_a_name_is_found_by_its_own_text_in_any_case(tmp_path, name, terms) -> None:
    client = build_test_client(tmp_path)
    headers = _headers(_token(client))
    sessions = client.app.state.container.sessions
    for session_id, text in (("hit", name), ("other", "Ana station 50 a")):
        asyncio.run(sessions.write({"id": session_id, "name": text}))
    for term in terms:
        answer = client.get("/api/sessions", params={"q": term}, headers=headers)
        assert [row["id"] for row in answer.json()["sessions"]] == ["hit"], term
