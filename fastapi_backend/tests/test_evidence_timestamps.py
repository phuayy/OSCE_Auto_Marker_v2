"""An evidence timestamp names one second, whoever reads it.

A model cites a moment as text. The content and communication scorers write it
onto the sheet, the panel adjudicator centres its transcript window on it, and
the workspace seeks the player to it. Each used to read the text with its own
pattern: a leading field of two digits at most (``120:05`` became ``00:20:05``)
and, in the browser, ``.9`` as nine milliseconds. The fixture below is read by
this file and by test/evidenceTimestamp.test.mjs, so both languages answer the
same second for every case.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

from app.core.scorer_utils import evidence_timestamp_seconds, normalize_timestamp
from app.pipeline.marking.reconciliation import transcript_window

ROOT = Path(__file__).resolve().parents[2]
CASES = json.loads((ROOT / "test" / "fixtures" / "evidence_timestamps.json").read_text(encoding="utf-8"))
NAMED = [c for c in CASES if c["normalized"] is not None]


def _script(name: str):
    scripts = str(ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module(name)


@pytest.mark.parametrize("case", CASES, ids=lambda c: repr(c["input"]))
def test_every_reader_names_the_fixture_second(case):
    assert evidence_timestamp_seconds(case["input"]) == case["seconds"], case["why"]
    assert normalize_timestamp(case["input"]) == case["normalized"], case["why"]


@pytest.mark.parametrize("case", NAMED, ids=lambda c: repr(c["input"]))
def test_a_normalised_timestamp_reads_back_as_itself(case):
    assert normalize_timestamp(case["normalized"]) == case["normalized"]


def _content_reply(timestamp: str) -> dict:
    return {"criteria": [{"id": 1, "label": "Asks about allergies", "value": "Yes", "reason": "r", "timestamp": timestamp}]}


def test_content_sheet_records_a_three_digit_minute_citation_whole():
    sheet, issues = _script("content_marking").validate_output(
        _content_reply("120:05"), [{"label": "Asks about allergies", "is_critical": False}]
    )
    assert sheet["criteria"][0]["timestamp"] == "02:00:05"
    assert not [issue for issue in issues if "timestamp" in issue]


def test_content_sheet_sends_an_impossible_time_back_for_repair():
    _, issues = _script("content_marking").validate_output(
        _content_reply("00:60:00"), [{"label": "Asks about allergies", "is_critical": False}]
    )
    assert any("timestamp" in issue for issue in issues)


def test_communication_sheet_records_a_three_digit_minute_citation_whole():
    rubric = {
        "criteria": [{"id": 1, "label": "Builds rapport", "indicators": ["x"]}],
        "scoring_scale": {"All": 3, "Most": 2, "Some": 1, "None": 0},
    }
    reply = {
        "session_id": "s",
        "criteria": [{"id": 1, "score_label": "All", "evidence": "e", "timestamp": "120:05"}],
        "overall_summary": "ok",
    }
    sheet, issues = _script("nvidia_osce_communication").validate_output(reply, rubric)
    assert sheet["criteria"][0]["timestamp"] == "02:00:05"
    assert not [issue for issue in issues if "timestamp" in issue]


def test_adjudicator_window_centres_on_a_three_digit_minute_citation():
    transcript = {
        "segments": [
            {"speaker": "SPEAKER_00", "start": 1205.0, "end": 1207.0, "text": "twenty minutes in"},
            {"speaker": "SPEAKER_01", "start": 7204.0, "end": 7206.0, "text": "two hours in"},
        ]
    }
    window = transcript_window(transcript, "120:05")
    assert "two hours in" in window
    assert "twenty minutes in" not in window
