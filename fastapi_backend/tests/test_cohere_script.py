"""``scripts/cohere_transcribe.py`` without its model: no word may be lost, and
every word must carry a usable time."""
from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cohere_transcribe as script  # noqa: E402
from transcription_script import (  # noqa: E402
    EXIT_DOWNLOAD_FAILED,
    EXIT_INSUFFICIENT_MEMORY,
    EXIT_NOT_INSTALLED,
    EXIT_USAGE,
    WeightsUnavailable,
)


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


def test_a_word_said_again_after_a_symbol_keeps_the_time_it_was_heard_at() -> None:
    # Two people may have said them, so a moved time is a wrong speaker.
    chunks = [chunk("no", 1.0, 1.2), chunk("no", 5.0, 5.2), chunk("no", 6.0, 6.2)]

    assert spans(script.timed_words("no - no no", chunks, 0.0, 30.0)) == [
        ("no", 1.0, 1.2),
        ("-", 1.2, 2.2),
        ("no", 5.0, 5.2),
        ("no", 6.0, 6.2),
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


def run_with_soundfile(monkeypatch, tmp_path: Path, source: str) -> int:
    """One run in an environment whose ``soundfile`` module is ``source``."""
    (tmp_path / "soundfile.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "soundfile", raising=False)
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace())
    monkeypatch.setattr(script, "installed", lambda: True)
    try:
        return script.main(["--audio", "a.wav", "--output", str(tmp_path / "o.json")])
    finally:
        sys.modules.pop("soundfile", None)


@pytest.mark.parametrize(
    "error, code",
    [
        ("OSError('sndfile library not found')", EXIT_NOT_INSTALLED),
        ("OSError(12, 'Cannot allocate memory')", EXIT_INSUFFICIENT_MEMORY),
    ],
)
def test_a_package_whose_native_library_will_not_load(monkeypatch, capsys, tmp_path, error: str, code: int) -> None:
    # The probe finds the package, and only importing it shows it is unusable.
    assert run_with_soundfile(monkeypatch, tmp_path, f"raise {error}") == code
    assert error.split("'")[1] in capsys.readouterr().err


def test_an_unreadable_recording_is_not_a_missing_package(monkeypatch, tmp_path) -> None:
    with pytest.raises(OSError, match="no such recording"):
        run_with_soundfile(monkeypatch, tmp_path, "def read(*a, **k): raise OSError('no such recording')")


@pytest.mark.parametrize(
    ("device", "native_bfloat16", "expected"),
    [("cuda", True, "bfloat16"), ("cuda", False, "float16"), ("cpu", False, "float32")],
)
def test_the_precision_is_one_the_card_really_has(
    monkeypatch: pytest.MonkeyPatch, device: str, native_bfloat16: bool, expected: str
) -> None:
    # A T4 answers "yes" to bfloat16 unless emulation is ruled out.
    cuda = SimpleNamespace(is_bf16_supported=lambda including_emulation=True: including_emulation or native_bfloat16)
    torch = SimpleNamespace(cuda=cuda, bfloat16="bfloat16", float16="float16", float32="float32")
    loaded: dict[str, str] = {}

    def from_pretrained(_path: str, *, device_map: str, dtype: str) -> SimpleNamespace:
        loaded[device_map] = dtype
        return SimpleNamespace(eval=lambda: None)

    processor = SimpleNamespace(alignment_tokenizer="a", tokenizer="text")
    transformers = SimpleNamespace(
        AutoProcessor=SimpleNamespace(from_pretrained=lambda _path: processor),
        AutoModelForSpeechSeq2Seq=SimpleNamespace(from_pretrained=from_pretrained),
    )
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "transformers", transformers)

    script.load("model-folder", device)

    assert loaded == {device: expected}
