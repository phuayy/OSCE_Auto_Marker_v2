"""What happens when the selected engine is not installed here.

A session once failed at transcription, three times over, because Settings named
an engine whose packages a ``uv sync`` had removed: a plain ``RuntimeError`` the
queue retried. Nothing about the recording was wrong.

Two fixes, pinned here. The router asks the engine's own availability probe (the
one the settings screen reads) *before* running it, and hands an unavailable
engine's run to the default engine the way it already does for a host that is
out of memory. And the engine classifies the script's "not installed" exit code
as a typed, non-retryable failure, so the case the probe's cache misses is still
not retried.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from app.core.exceptions import (
    HOST_CANNOT_RUN_ENGINE_ERRORS,
    AppError,
    TranscriptionEngineUnavailableError,
    TranscriptionResourceError,
)
from app.pipeline.transcription.base import EngineAvailability, TranscriptionRequest, TranscriptionResult
from app.pipeline.transcription.subprocess_engine import EXIT_DOWNLOAD_FAILED, EXIT_NOT_INSTALLED
from app.services.job_queue_service import is_retryable_failure

from tests.fixtures.plain_text_engine import PlainTextEngine
from tests.test_subprocess_engine import transcribe
from tests.test_transcription_memory_failure import (
    ResourceStarvedEngine,
    build_with_failure,
    run_router,
    script,
)
from tests.test_transcription_router import RecordingEngine

# The runner's message for that failure.
NOT_INSTALLED_FAILURE = (
    "Plain Text 1B transcription failed with exit code 3.\nThe toolkit is not installed."
)


class NotInstalledEngine(RecordingEngine):
    """An engine whose environment is not installed here."""

    descriptor = replace(
        RecordingEngine.descriptor,
        id="not-installed",
        label="Not Installed Engine",
        requirements="Install it with: uv sync --project engines/not-installed.",
    )

    async def availability(self) -> EngineAvailability:
        return EngineAvailability(False, "The toolkit is not installed in the backend environment.")

    async def transcribe(self, request: TranscriptionRequest) -> TranscriptionResult:
        raise AssertionError("an engine that reports itself unavailable must not be run")


# --- the error class ---------------------------------------------------------


def test_an_unavailable_engine_is_never_retried() -> None:
    # The toolkit will be just as absent on the next attempt; each retry only
    # delays the sentence the operator has to act on.
    assert is_retryable_failure(TranscriptionEngineUnavailableError("not installed")) is False
    assert TranscriptionEngineUnavailableError("not installed").status_code == 503


def test_the_router_treats_both_host_failures_alike() -> None:
    assert TranscriptionResourceError in HOST_CANNOT_RUN_ENGINE_ERRORS
    assert TranscriptionEngineUnavailableError in HOST_CANNOT_RUN_ENGINE_ERRORS
    assert all(issubclass(error, AppError) for error in HOST_CANNOT_RUN_ENGINE_ERRORS)


# --- the router: the selected engine is asked before it is run ---------------


def test_an_engine_that_is_not_installed_hands_the_run_to_the_default_engine(tmp_path: Path) -> None:
    fallback = RecordingEngine()
    router, events, session, audio_info = run_router(
        tmp_path,
        {"not-installed": NotInstalledEngine(), "recording": fallback},
        selected="not-installed",
        default_engine_id="recording",
    )

    result = asyncio.run(router.transcribe(session, audio_info))

    assert result.engine_id == "recording"
    assert result.metadata["fallbackFrom"] == "not-installed"
    assert "not installed" in result.metadata["fallbackReason"]
    # The engine's own install instructions travel with the reason.
    assert "uv sync --project engines/not-installed" in result.metadata["fallbackReason"]
    assert len(fallback.requests) == 1
    messages = [payload.get("message", "") for _sid, event, payload in events.items if event == "log"]
    assert any("could not run here" in message for message in messages)
    assert any("Falling back to Recording Engine" in message for message in messages)


def test_the_fallback_runs_with_its_own_saved_options(tmp_path: Path) -> None:
    fallback = RecordingEngine()
    router, _, session, audio_info = run_router(
        tmp_path,
        {"not-installed": NotInstalledEngine(), "recording": fallback},
        selected="not-installed",
        default_engine_id="recording",
    )

    asyncio.run(router.transcribe(session, audio_info))

    assert fallback.requests[0].options == fallback.resolve_options(None)


def test_no_fallback_when_the_default_engine_is_the_missing_one(tmp_path: Path) -> None:
    router, _, session, audio_info = run_router(
        tmp_path,
        {"not-installed": NotInstalledEngine()},
        selected="not-installed",
        default_engine_id="not-installed",
    )

    with pytest.raises(TranscriptionEngineUnavailableError) as excinfo:
        asyncio.run(router.transcribe(session, audio_info))

    message = excinfo.value.message
    assert "Not Installed Engine (not-installed)" in message
    assert "uv sync --project engines/not-installed" in message
    assert "Settings" in message
    assert excinfo.value.retryable is False


def test_the_built_in_engine_stands_in_when_the_configured_default_cannot_run(tmp_path: Path) -> None:
    # TRANSCRIPTION_ENGINE names the engine that cannot run, so "the default"
    # is no fallback at all. Seen in a real run 0.3 GB short of memory.
    built_in = RecordingEngine()
    router, _, session, audio_info = run_router(
        tmp_path,
        {"not-installed": NotInstalledEngine(), "whisperx": built_in},
        selected="not-installed",
        default_engine_id="not-installed",
    )

    result = asyncio.run(router.transcribe(session, audio_info))

    assert len(built_in.requests) == 1
    assert result.metadata["fallbackFrom"] == "not-installed"


def test_the_built_in_engine_stands_in_when_the_configured_default_is_another_missing_engine(tmp_path: Path) -> None:
    # Two optional engines, neither installed: one selected, one in
    # TRANSCRIPTION_ENGINE. WhisperX can still do the work.
    built_in = RecordingEngine()
    router, _, session, audio_info = run_router(
        tmp_path,
        {"not-installed": NotInstalledEngine(), "also-missing": NotInstalledEngine(), "whisperx": built_in},
        selected="not-installed",
        default_engine_id="also-missing",
    )

    result = asyncio.run(router.transcribe(session, audio_info))

    assert len(built_in.requests) == 1
    assert result.metadata["fallbackFrom"] == "not-installed"


def test_the_built_in_engine_stands_in_when_the_configured_default_runs_out_of_memory(tmp_path: Path) -> None:
    built_in = RecordingEngine()
    router, _, session, audio_info = run_router(
        tmp_path,
        {"not-installed": NotInstalledEngine(), "starved": ResourceStarvedEngine(), "whisperx": built_in},
        selected="not-installed",
        default_engine_id="starved",
    )

    asyncio.run(router.transcribe(session, audio_info))

    assert len(built_in.requests) == 1


def test_an_unavailable_fallback_surfaces_the_original_failure(tmp_path: Path) -> None:
    class AlsoMissing(NotInstalledEngine):
        descriptor = replace(NotInstalledEngine.descriptor, id="also-missing", label="Also Missing")

    router, _, session, audio_info = run_router(
        tmp_path,
        {"not-installed": NotInstalledEngine(), "also-missing": AlsoMissing()},
        selected="not-installed",
        default_engine_id="also-missing",
    )

    with pytest.raises(TranscriptionEngineUnavailableError, match="Not Installed Engine"):
        asyncio.run(router.transcribe(session, audio_info))


def test_an_available_engine_is_not_second_guessed(tmp_path: Path) -> None:
    # The probe is a gate, not a substitute for running: an engine that says it
    # can run is run, and its own failures keep their own class.
    engine = RecordingEngine()
    router, _, session, audio_info = run_router(
        tmp_path,
        {"recording": engine},
        selected="recording",
        default_engine_id="recording",
    )

    result = asyncio.run(router.transcribe(session, audio_info))

    assert result.engine_id == "recording"
    assert "fallbackFrom" not in result.metadata
    assert len(engine.requests) == 1


# --- the engine: the script's exit code is classified ------------------------


def test_the_scripts_not_installed_exit_code_becomes_a_typed_failure(tmp_path: Path) -> None:
    # The availability answer is cached for a minute, so an environment that
    # goes between the probe and the run reaches the subprocess. Its exit code
    # must still read as "not installed", not as a failure worth retrying.
    engine, _, _ = build_with_failure(tmp_path, NOT_INSTALLED_FAILURE)

    with pytest.raises(TranscriptionEngineUnavailableError) as excinfo:
        transcribe(engine, tmp_path)

    message = excinfo.value.message
    assert "Plain Text 1B (plain-text)" in message
    assert PlainTextEngine.not_installed_reason in message
    assert "uv sync --frozen --project engines/plain-text" in message
    assert "Settings" in message
    assert excinfo.value.retryable is False


def test_the_engine_and_the_script_agree_on_the_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(script, "installed", lambda: False)

    code = script.main(["--audio", str(tmp_path / "a.wav"), "--output", str(tmp_path / "o.json")])

    assert code == EXIT_NOT_INSTALLED
    assert "uv sync --frozen --project engines/cohere-transcribe" in capsys.readouterr().err


def test_weights_that_cannot_be_fetched_are_a_host_failure_too(tmp_path: Path) -> None:
    engine, _, _ = build_with_failure(
        tmp_path,
        f"Plain Text 1B transcription failed with exit code {EXIT_DOWNLOAD_FAILED}.\nmodel-download-failed: offline",
    )

    with pytest.raises(TranscriptionEngineUnavailableError, match="could not be downloaded"):
        transcribe(engine, tmp_path)


def test_other_exit_codes_are_still_left_alone(tmp_path: Path) -> None:
    engine, _, _ = build_with_failure(tmp_path, "Plain Text 1B transcription failed with exit code 1.\nSyntaxError")

    with pytest.raises(RuntimeError) as excinfo:
        transcribe(engine, tmp_path)

    assert not isinstance(excinfo.value, AppError)
