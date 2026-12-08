"""One rule for what a session name is — shared with src/lib/sessionName.js."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.domain import session_names
from app.domain.session_names import (
    SESSION_NAME_MAX_LENGTH,
    normalize_session_name,
    session_name_key,
    validate_session_name,
)
from app.schemas import sessions as session_schemas
from app.schemas import uploads as upload_schemas

FIXTURE = Path(__file__).resolve().parents[2] / "test" / "fixtures" / "session_names.json"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_fixture_is_substantial():
    assert len(CASES) >= 12


@pytest.mark.parametrize("case", CASES, ids=lambda c: repr(c["input"])[:30])
def test_parity_fixture(case):
    assert normalize_session_name(case["input"]) == case["normalized"]
    assert session_name_key(case["input"]) == case["key"]
    if case["error"]:
        with pytest.raises(ValueError, match=case["error"].rstrip(".")):
            validate_session_name(case["input"])
    else:
        assert validate_session_name(case["input"]) == case["normalized"]


def test_nfc_composed_and_decomposed_share_a_key():
    assert session_name_key("Café") == session_name_key("Café")
    assert normalize_session_name("Café") == "Café"


def test_whitespace_runs_collapse():
    assert normalize_session_name(" a \t\n b  ") == "a b"


def test_key_uses_casefold():
    assert session_name_key("STRASSE") == session_name_key("straße")


def test_cut_leaves_no_trailing_space():
    name = "a" * (SESSION_NAME_MAX_LENGTH - 1) + " bbb"
    assert normalize_session_name(name) == "a" * (SESSION_NAME_MAX_LENGTH - 1)


def test_none_is_empty_and_normalize_never_raises():
    assert normalize_session_name(None) == ""
    assert normalize_session_name("\u0000") == "\u0000"


def test_control_and_zero_width_rejected():
    with pytest.raises(ValueError, match="control characters"):
        validate_session_name("a\u0007b")
    with pytest.raises(ValueError, match="control characters"):
        validate_session_name("a​b")


def test_blank_is_required_error():
    with pytest.raises(ValueError, match="Session name is required."):
        validate_session_name("  \t ")


def test_one_constant_everywhere():
    assert session_names.SESSION_NAME_MAX_LENGTH == 80
    assert upload_schemas.SESSION_NAME_MAX_LENGTH is SESSION_NAME_MAX_LENGTH
    assert Settings().session_name_max_length == SESSION_NAME_MAX_LENGTH


def test_rename_request_truncates_after_normalising():
    request = session_schemas.RenameSessionRequest(name="  " + "x" * 100 + "  ")
    assert request.name == "x" * SESSION_NAME_MAX_LENGTH


def test_rename_request_collapses_whitespace():
    assert session_schemas.RenameSessionRequest(name="a \t b").name == "a b"


def test_rename_request_rejects_blank_and_control():
    with pytest.raises(ValidationError):
        session_schemas.RenameSessionRequest(name="   ")
    with pytest.raises(ValidationError):
        session_schemas.RenameSessionRequest(name="a\u0007")


def test_upload_name_normalises_and_blank_is_none():
    class Probe(upload_schemas.UploadMetadataMixin):
        pass

    assert Probe(sessionName="  a \n b ").sessionName == "a b"
    assert Probe(sessionName="   ").sessionName is None
    assert Probe(sessionName="y" * 100).sessionName == "y" * SESSION_NAME_MAX_LENGTH
