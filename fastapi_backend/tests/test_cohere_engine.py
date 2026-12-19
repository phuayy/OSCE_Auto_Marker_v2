"""The Cohere Transcribe engine: what it adds to ``SubprocessEngine``.

It has an environment of its own and its script times every word, so those two
are what is checked here. The shared behaviour is covered in
``test_subprocess_engine``.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import Settings
from app.core.exceptions import EmptyTranscriptError, TranscriptionEngineUnavailableError
from app.core.process import CommandResult, CommandRunner
from app.core.resources import ResourceLease
from app.pipeline.media import MediaPipeline
from app.pipeline.transcription import subprocess_engine
from app.pipeline.transcription.base import TranscriptionRequest
from app.pipeline.transcription.cohere_transcribe_engine import CohereTranscribeEngine
from app.pipeline.transcription.diarization import DIARIZATION_SCHEMA, PyannoteDiarizer, segments_from_words
from tests.fixtures.events import RecordingEvents

WORDS = [
    {"text": "Any", "start": 0.0, "end": 0.3},
    {"text": "allergies?", "start": 0.3, "end": 0.9},
    {"text": "No.", "start": 1.2, "end": 1.5},
]
TURNS = [
    {"start": 0.0, "end": 1.0, "speaker": "SPEAKER_00"},
    {"start": 1.1, "end": 2.0, "speaker": "SPEAKER_01"},
]


class FakeRunner:
    def __init__(self, words: list[dict[str, Any]]) -> None:
        self.words = words
        self.calls: list[tuple[str, list[str], dict[str, Any]]] = []

    async def run(self, command: str, args: list[str], _label: str, **kwargs: Any) -> CommandResult:
        self.calls.append((command, list(args), kwargs))
        if command == "ffmpeg":
            Path(args[-1]).write_bytes(b"wav")
        elif "--output" in args:
            diarizing = Path(args[0]).name == "pyannote_diarize.py"
            payload = (
                {"schema": DIARIZATION_SCHEMA, "turns": TURNS}
                if diarizing
                else {"schema": "cohere-words-v1", "words": self.words}
            )
            Path(args[args.index("--output") + 1]).write_text(json.dumps(payload), encoding="utf-8")
        return CommandResult(stdout="cohere-ready", stderr="")

    def call(self, script: str) -> tuple[str, list[str], dict[str, Any]]:
        return next(call for call in self.calls if Path(call[1][0]).name == script)


def build(tmp_path: Path, runner: Any, **overrides: Any) -> CohereTranscribeEngine:
    scripts = tmp_path / "scripts"
    scripts.mkdir(exist_ok=True)
    for name in ("cohere_transcribe.py", "pyannote_diarize.py"):
        (scripts / name).write_text("# stub", encoding="utf-8")
    settings = Settings(
        root_dir=tmp_path,
        backend_root=tmp_path,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        scorer_python_bin="backend-python",
        **overrides,
    )
    events = RecordingEvents()
    auth = SimpleNamespace(runtime=SimpleNamespace(whisperx_hf_token="hf-token"))
    media = MediaPipeline(settings, runner, events, auth, gpu=ResourceLease.unbounded())
    return CohereTranscribeEngine(settings, runner, events, media, PyannoteDiarizer(settings, runner, events, auth))


def transcribe(engine: CohereTranscribeEngine, tmp_path: Path, **options: Any):
    audio = tmp_path / "clip.mp3"
    audio.write_bytes(b"mp3")
    request = TranscriptionRequest(
        session_id="s1",
        audio_path=audio,
        audio_file_name="clip.mp3",
        output_dir=tmp_path / "out",
        language="en",
        options=engine.resolve_options(options),
    )
    return asyncio.run(engine.transcribe(request))


def install_environment(tmp_path: Path) -> Path:
    folder, name = ("Scripts", "python.exe") if sys.platform == "win32" else ("bin", "python")
    python = tmp_path / "engines" / "cohere-transcribe" / ".venv" / folder / name
    python.parent.mkdir(parents=True)
    python.write_bytes(b"")
    return python


def test_each_reply_is_its_own_line_with_its_own_speaker(tmp_path: Path) -> None:
    result = transcribe(build(tmp_path, FakeRunner(WORDS)), tmp_path)

    document = json.loads(result.json_path.read_text(encoding="utf-8"))
    assert [(line["speaker"], line["text"]) for line in document["segments"]] == [
        ("SPEAKER_00", "Any allergies?"),
        ("SPEAKER_01", "No."),
    ]
    assert document["engine"] == result.engine_id == "cohere-transcribe"
    assert result.diarized is True
    assert "[SPEAKER_01] No." in result.srt_path.read_text(encoding="utf-8")


def test_the_model_runs_in_its_own_environment_and_diarisation_in_the_backends(tmp_path: Path) -> None:
    python = install_environment(tmp_path)
    runner = FakeRunner(WORDS)

    transcribe(build(tmp_path, runner), tmp_path)

    assert runner.call("cohere_transcribe.py")[0] == str(python)
    assert runner.call("pyannote_diarize.py")[0] == "backend-python"


def test_the_interpreter_can_be_set_by_hand(tmp_path: Path) -> None:
    runner = FakeRunner(WORDS)

    transcribe(build(tmp_path, runner, cohere_python_bin="/opt/cohere/python"), tmp_path)

    assert runner.call("cohere_transcribe.py")[0] == "/opt/cohere/python"


def test_the_huggingface_token_never_reaches_a_model_that_is_not_gated(tmp_path: Path) -> None:
    runner = FakeRunner(WORDS)

    transcribe(build(tmp_path, runner), tmp_path)

    assert "HF_TOKEN" not in runner.call("cohere_transcribe.py")[2]["env"]
    assert runner.call("pyannote_diarize.py")[2]["env"]["HF_TOKEN"] == "hf-token"


def test_a_missing_environment_is_unavailable_and_says_how_to_build_it(tmp_path: Path) -> None:
    runner = FakeRunner(WORDS)
    engine = build(tmp_path, runner)

    availability = asyncio.run(engine.availability())

    assert availability.available is False
    assert "engines/cohere-transcribe" in availability.reason
    assert "uv sync --frozen --project engines/cohere-transcribe" in engine.descriptor.requirements
    assert runner.calls == []  # nothing to start


def test_an_installed_environment_is_available(tmp_path: Path) -> None:
    install_environment(tmp_path)

    assert asyncio.run(build(tmp_path, FakeRunner(WORDS)).availability()).available is True


def test_an_environment_deleted_after_the_probe_is_not_worth_a_retry(tmp_path: Path) -> None:
    # The real runner, so this is what a missing interpreter really raises.
    engine = build(tmp_path, CommandRunner(tmp_path))

    async def wav(*_args: Any) -> Path:
        return tmp_path / "clip.wav"

    engine.media.prepare_transcription_wav = wav

    with pytest.raises(TranscriptionEngineUnavailableError, match="engines/cohere-transcribe"):
        transcribe(engine, tmp_path)


def test_silence_is_an_empty_transcript_not_a_crash(tmp_path: Path) -> None:
    with pytest.raises(EmptyTranscriptError, match="Cohere"):
        transcribe(build(tmp_path, FakeRunner([])), tmp_path)


def test_the_transcript_mode_reaches_the_script(tmp_path: Path) -> None:
    runner = FakeRunner(WORDS)
    engine = build(tmp_path, runner)

    transcribe(engine, tmp_path)
    assert engine.default_options()["transcriptMode"] == "verbatim"
    args = runner.call("cohere_transcribe.py")[1]
    assert args[args.index("--transcript-mode") + 1] == "verbatim"

    runner.calls.clear()
    transcribe(engine, tmp_path, transcriptMode="clean")
    args = runner.call("cohere_transcribe.py")[1]
    assert args[args.index("--transcript-mode") + 1] == "clean"


@pytest.mark.parametrize("language, available", [("en", True), ("", True), ("hi", False), ("English", False)])
def test_a_language_the_model_does_not_know_is_answered_before_a_run(
    tmp_path: Path, language: str, available: bool
) -> None:
    # WhisperX knows more languages, so the router can hand the run to it.
    install_environment(tmp_path)
    engine = build(tmp_path, FakeRunner(WORDS), whisperx_language=language)

    answer = asyncio.run(engine.availability())

    assert answer.available is available
    assert available or f"'{language}'" in answer.reason


def test_labelling_the_words_leaves_the_event_loop_free(tmp_path: Path, monkeypatch) -> None:
    # Every word is compared with every turn: seconds, for an hour of speech.
    threads: list[int] = []

    def record(words, turns):
        threads.append(threading.get_ident())
        return segments_from_words(words, turns)

    monkeypatch.setattr(subprocess_engine, "segments_from_words", record)
    transcribe(build(tmp_path, FakeRunner(WORDS)), tmp_path)

    assert threads and threading.get_ident() not in threads
