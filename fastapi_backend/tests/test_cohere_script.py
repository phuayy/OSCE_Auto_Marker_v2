"""``scripts/cohere_transcribe.py`` without its model: no word may be lost, and
every word must carry a usable time."""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cohere_transcribe as script  # noqa: E402
from transcription_script import EXIT_DOWNLOAD_FAILED, EXIT_NOT_INSTALLED, EXIT_USAGE, WeightsUnavailable  # noqa: E402


def chunk(text: str, start: float, end: float) -> dict[str, Any]:
    return {"text": text, "timestamp": (start, end)}


def spans(words: list[dict[str, Any]]) -> list[tuple[str, float, float]]:
    return [(word["text"], word["start"], word["end"]) for word in words]


def test_word_times_are_moved_to_their_place_in_the_recording() -> None:
    words = script.timed_words("Good morning.", [chunk("Good", 0.1, 0.4), chunk("morning.", 0.5, 0.9)], 35.0, 70.0)

    assert spans(words) == [("Good", 35.1, 35.4), ("morning.", 35.5, 35.9)]


def test_a_symbol_the_aligner_leaves_out_is_put_back_between_its_neighbours() -> None:
    words = script.timed_words("salt & water", [chunk("salt", 0.0, 0.4), chunk("water", 0.8, 1.2)], 0.0, 30.0)

    assert spans(words) == [("salt", 0.0, 0.4), ("&", 0.4, 0.8), ("water", 0.8, 1.2)]


def test_a_stretch_nobody_could_time_is_spread_over_its_audio() -> None:
    # Otherwise thirty seconds of speech lands on one instant and is credited
    # to whoever was speaking then.
    words = script.timed_words("one two three four", [], 30.0, 34.0)

    assert [word["start"] for word in words] == [30.0, 31.0, 32.0, 33.0]


def test_a_lone_symbol_does_not_fill_a_long_silence() -> None:
    # Fourteen quiet seconds would otherwise count as speech.
    words = script.timed_words("Okay — so", [chunk("Okay", 0.0, 1.0), chunk("so", 15.0, 15.5)], 0.0, 30.0)

    assert spans(words) == [("Okay", 0.0, 1.0), ("—", 1.0, 2.0), ("so", 15.0, 15.5)]


def test_text_written_without_spaces_is_kept_whole() -> None:
    words = script.timed_words("你好吗?我很好。", [chunk(c, i * 0.3, i * 0.3 + 0.3) for i, c in enumerate("你好吗我很好")], 0.0, 3.0)

    assert "".join(word["text"] for word in words) == "你好吗?我很好。"


def test_repeated_words_keep_their_order() -> None:
    chunks = [chunk("no", 0.0, 0.2), chunk("no", 0.3, 0.5), chunk("pain", 0.6, 0.9)]

    assert spans(script.timed_words("no - no pain", chunks, 0.0, 5.0)) == [
        ("no", 0.0, 0.2),
        ("-", 0.2, 0.3),
        ("no", 0.3, 0.5),
        ("pain", 0.6, 0.9),
    ]


def test_silence_has_no_words() -> None:
    assert script.timed_words("", [], 0.0, 30.0) == []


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


def test_the_probe_names_every_package_a_run_imports() -> None:
    # An interrupted install leaves some of them behind.
    project = tomllib.loads((SCRIPTS.parent / "engines/cohere-transcribe/pyproject.toml").read_text(encoding="utf-8"))
    declared = {re.split(r"[<>=]", requirement)[0] for requirement in project["project"]["dependencies"]}

    assert declared <= set(script.PACKAGES)


@pytest.mark.parametrize(
    "error, code",
    [
        (ModuleNotFoundError("No module named 'soundfile'"), EXIT_NOT_INSTALLED),
        (WeightsUnavailable("LocalEntryNotFoundError: offline"), EXIT_DOWNLOAD_FAILED),
    ],
)
def test_a_run_this_host_cannot_do_has_its_own_exit_code(monkeypatch, capsys, tmp_path, error, code: int) -> None:
    def fail(_args: Any) -> int:
        raise error

    monkeypatch.setattr(script, "installed", lambda: True)
    monkeypatch.setattr(script, "run", fail)

    assert script.main(["--audio", "a.wav", "--output", str(tmp_path / "o.json")]) == code
    assert str(error) in capsys.readouterr().err
