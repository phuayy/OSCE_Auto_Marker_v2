"""``scripts/cohere_transcribe.py`` without its model: no word may be lost, and
every word must carry a usable time."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cohere_transcribe as script  # noqa: E402
from transcription_script import EXIT_NOT_INSTALLED, EXIT_USAGE  # noqa: E402


def chunk(text: str, start: float, end: float) -> dict[str, Any]:
    return {"text": text, "timestamp": (start, end)}


def spans(words: list[dict[str, Any]]) -> list[tuple[str, float, float]]:
    return [(word["text"], word["start"], word["end"]) for word in words]


def test_word_times_are_moved_to_their_place_in_the_recording() -> None:
    words = script.timed_words("Good morning.", [chunk("Good", 0.1, 0.4), chunk("morning.", 0.5, 0.9)], 35.0, 70.0, "en")

    assert spans(words) == [("Good", 35.1, 35.4), ("morning.", 35.5, 35.9)]


def test_a_symbol_the_aligner_leaves_out_is_put_back_between_its_neighbours() -> None:
    words = script.timed_words("salt & water", [chunk("salt", 0.0, 0.4), chunk("water", 0.8, 1.2)], 0.0, 30.0, "en")

    assert spans(words) == [("salt", 0.0, 0.4), ("&", 0.4, 0.8), ("water", 0.8, 1.2)]


def test_a_stretch_nobody_could_time_is_spread_over_its_audio() -> None:
    # Otherwise thirty seconds of speech lands on one instant and is credited
    # to whoever was speaking then.
    words = script.timed_words("one two three four", [], 30.0, 34.0, "en")

    assert [word["start"] for word in words] == [30.0, 31.0, 32.0, 33.0]


def test_repeated_words_keep_their_order() -> None:
    chunks = [chunk("no", 0.0, 0.2), chunk("no", 0.3, 0.5), chunk("pain", 0.6, 0.9)]

    assert spans(script.timed_words("no - no pain", chunks, 0.0, 5.0, "en")) == [
        ("no", 0.0, 0.2),
        ("-", 0.2, 0.3),
        ("no", 0.3, 0.5),
        ("pain", 0.6, 0.9),
    ]


def test_silence_has_no_words() -> None:
    assert script.timed_words("", [], 0.0, 30.0, "en") == []


@pytest.mark.parametrize("flag, said", [(True, "cohere-ready"), (False, "cohere-missing")])
def test_the_probe_prints_what_the_engine_looks_for(monkeypatch, capsys, flag: bool, said: str) -> None:
    from app.pipeline.transcription.cohere_transcribe_engine import CohereTranscribeEngine

    monkeypatch.setattr(script, "installed", lambda: flag)

    assert script.main(["--check"]) == 0
    assert capsys.readouterr().out.strip() == said
    assert (CohereTranscribeEngine.ready_token in said) is flag


def test_the_script_and_the_engine_agree_on_the_schema() -> None:
    from app.pipeline.transcription.cohere_transcribe_engine import CohereTranscribeEngine

    assert CohereTranscribeEngine.schema == script.SCHEMA


def test_a_run_outside_its_environment_says_how_to_install_it(monkeypatch, capsys, tmp_path: Path) -> None:
    monkeypatch.setattr(script, "installed", lambda: False)

    assert script.main(["--audio", "a.wav", "--output", str(tmp_path / "o.json")]) == EXIT_NOT_INSTALLED
    assert "uv sync --frozen --project engines/cohere-transcribe" in capsys.readouterr().err
    assert script.main([]) == EXIT_USAGE
