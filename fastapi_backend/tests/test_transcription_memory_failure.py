"""What happens when the host cannot hold the model.

A run once died on a 5 GB checkpoint with ``OSError: The paging file is too
small for this operation to complete. (os error 1455)``, and the same host later
died harder, with ``exit code 3221225477`` and no message at all: Windows had
refused the commit and the allocator wrote to the buffer anyway. Both surfaced
as a plain failure, so the job queue spent every attempt reproducing them.

These tests pin what came of it: the script and the engine both classify
exhaustion, a crash included, as a typed failure with a message an operator can
act on; the queue does not retry it; and the router finishes the session on
another engine.
"""
from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import Settings
from app.core.exceptions import AppError, EmptyTranscriptError, TranscriptionResourceError
from app.pipeline.media import MediaPipeline
from app.pipeline.transcription.base import (
    EngineAvailability,
    TranscriptionRequest,
    TranscriptionResult,
)
from app.pipeline.transcription.diarization import PyannoteDiarizer
from app.pipeline.transcription.subprocess_engine import (
    FATAL_EXIT_CODES,
    INSUFFICIENT_MEMORY_TOKEN,
    is_memory_exhaustion,
    memory_failure_message,
    native_crash_message,
    native_crash_reason,
)
from app.services.job_queue_service import is_retryable_failure

from tests.fixtures.plain_text_engine import SCRIPT, PlainTextEngine
from tests.test_subprocess_engine import FakeEvents, FakeRunner, transcribe
from tests.test_transcription_diarization import stub_script_root
from tests.test_transcription_router import RecordingEngine, StubAppSettings, build_router

# The scripts import their neighbour, transcription_script.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import cohere_transcribe as script  # noqa: E402
import transcription_script  # noqa: E402

# The tail of a real traceback: its last line is what has to be recognised.
PAGING_FILE_TRACEBACK = """Plain Text 1B transcription failed with exit code 1.
`torch_dtype` is deprecated! Use `dtype` instead!
Traceback (most recent call last):
  File "scripts/plain_text_transcribe.py", line 142, in run
    model = Model.from_pretrained(args.model)
  File "safetensors/torch.py", line 359, in load_file
    with safe_open(filename, framework="pt", device=device, backend=backend) as f:
OSError: The paging file is too small for this operation to complete. (os error 1455)"""


# --- the subprocess: classification -------------------------------------------


def paging_file_error() -> OSError:
    return OSError("The paging file is too small for this operation to complete. (os error 1455)")


@pytest.mark.parametrize(
    "error",
    [
        OSError("The paging file is too small for this operation to complete. (os error 1455)"),
        RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB"),
        RuntimeError("[enforce fail at alloc_cpu.cpp:117] . DefaultCPUAllocator: not enough memory"),
        MemoryError(),
    ],
)
def test_allocation_failures_are_recognised_by_the_script(error: BaseException) -> None:
    assert transcription_script.is_memory_exhaustion(error) is True


def test_a_windows_error_number_alone_is_enough() -> None:
    # A localised Windows build prints the message in another language; the
    # error number is the part that never changes.
    error = OSError(1455, "Le fichier de pagination est insuffisant")
    error.winerror = 1455
    assert transcription_script.is_memory_exhaustion(error) is True


def test_ordinary_failures_are_not_mistaken_for_exhaustion() -> None:
    assert transcription_script.is_memory_exhaustion(ValueError("bad audio")) is False
    assert transcription_script.is_memory_exhaustion(FileNotFoundError("model.safetensors")) is False


def raise_wrapped(inner: BaseException, outer: BaseException) -> BaseException:
    """``outer`` raised while ``inner`` was being handled, links and all."""
    try:
        raise inner
    except BaseException:  # noqa: BLE001 - re-raising is the point
        try:
            raise outer
        except BaseException as wrapped:  # noqa: BLE001
            return wrapped


def test_a_memory_error_wrapped_by_a_toolkit_is_still_recognised() -> None:
    # Verbatim from a failing run. The toolkit caught the MemoryError raised while
    # reading a vocabulary and re-raised its own summary, whose tail is
    # empty, because MemoryError carries no message. Reading only that summary,
    # the script concluded the checkpoint was broken.
    wrapped = raise_wrapped(
        MemoryError(),
        ValueError("Unable to instantiate HuggingFace AUTOTOKENIZER for Qwen/Qwen3-1.7B. Exception: "),
    )

    assert transcription_script.is_memory_exhaustion(wrapped) is True


def test_the_chain_is_followed_through_an_explicit_raise_from() -> None:
    outer = RuntimeError("could not load the checkpoint")
    outer.__cause__ = paging_file_error()

    assert transcription_script.is_memory_exhaustion(outer) is True


def test_a_wrapped_ordinary_failure_is_still_not_exhaustion() -> None:
    wrapped = raise_wrapped(FileNotFoundError("config.json"), ValueError("Unable to instantiate"))

    assert transcription_script.is_memory_exhaustion(wrapped) is False


def test_a_cyclic_exception_chain_terminates() -> None:
    first = ValueError("first")
    second = ValueError("second")
    first.__context__ = second
    second.__context__ = first

    assert transcription_script.is_memory_exhaustion(first) is False


def test_the_script_exits_with_the_memory_code_and_one_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A decode window that runs out of VRAM is just as permanent on this host
    # as a checkpoint that will not load.
    monkeypatch.setattr(script, "installed", lambda: True)

    def explode(_args: Any) -> int:
        raise RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB")

    monkeypatch.setattr(script, "run", explode)

    exit_code = script.main(
        ["--audio", str(tmp_path / "a.wav"), "--output", str(tmp_path / "a.json")]
    )

    assert exit_code == transcription_script.EXIT_INSUFFICIENT_MEMORY
    stderr = capsys.readouterr().err
    assert transcription_script.INSUFFICIENT_MEMORY_TOKEN in stderr
    assert "Traceback" not in stderr


def test_unrelated_script_failures_still_propagate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(script, "installed", lambda: True)

    def explode(_args: Any) -> int:
        raise ValueError("bad audio")

    monkeypatch.setattr(script, "run", explode)

    with pytest.raises(ValueError, match="bad audio"):
        script.main(["--audio", str(tmp_path / "a.wav"), "--output", str(tmp_path / "a.json")])


def test_the_engine_and_the_script_agree_on_the_token() -> None:
    # The engine greps stderr for this string; a drift on either side would
    # silently restore the retry-until-exhausted behaviour.
    assert transcription_script.INSUFFICIENT_MEMORY_TOKEN == INSUFFICIENT_MEMORY_TOKEN


# --- the engine: a typed failure instead of a traceback ----------------------


class ExplodingRunner(FakeRunner):
    """Runs everything normally except the model's script, which fails."""

    def __init__(self, *args: Any, failure: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.failure = failure

    async def run(self, command: str, args: list[str], label: str, **kwargs: Any):
        if Path(args[0]).name == SCRIPT:
            self.calls.append((command, list(args)))
            raise RuntimeError(self.failure)
        return await super().run(command, args, label, **kwargs)


def build_with_failure(tmp_path: Path, failure: str):
    """The engine wired exactly as ``test_subprocess_engine.build`` wires it,
    with a runner whose script fails the way the real one did."""
    settings = Settings(
        root_dir=stub_script_root(tmp_path),
        backend_root=tmp_path,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        scorer_python_bin="python",
    )
    runner = ExplodingRunner(settings, None, None, [], failure=failure)
    events = FakeEvents()
    auth = SimpleNamespace(runtime=SimpleNamespace(whisperx_hf_token="hf-token"))
    from app.core.resources import ResourceLease

    media = MediaPipeline(settings, runner, events, auth, gpu=ResourceLease.unbounded())
    diarizer = PyannoteDiarizer(settings, runner, events, auth)
    return PlainTextEngine(settings, runner, events, media, diarizer), runner, events


def test_a_paging_file_failure_becomes_a_typed_resource_error(tmp_path: Path) -> None:
    engine, _, _ = build_with_failure(tmp_path, PAGING_FILE_TRACEBACK)

    with pytest.raises(TranscriptionResourceError) as excinfo:
        transcribe(engine, tmp_path)

    message = excinfo.value.message
    assert "example/plain-text-1b" in message
    assert "paging file" in message.lower()
    assert "WhisperX" in message
    # The operator reads this on the session card; the frames name nothing they
    # can act on.
    assert "Traceback" not in message
    assert "safetensors" not in message


def test_the_scripts_own_token_is_recognised(tmp_path: Path) -> None:
    engine, _, _ = build_with_failure(
        tmp_path,
        f"Plain Text 1B transcription failed with exit code 5.\n{INSUFFICIENT_MEMORY_TOKEN} os error 1455",
    )

    with pytest.raises(TranscriptionResourceError):
        transcribe(engine, tmp_path)


def test_an_ordinary_subprocess_failure_is_left_alone(tmp_path: Path) -> None:
    # Still a plain RuntimeError, so the queue still retries it: a killed
    # process or a transient CUDA driver error is worth another attempt.
    engine, _, _ = build_with_failure(tmp_path, "Plain Text 1B transcription failed with exit code 1.\nSyntaxError")

    with pytest.raises(RuntimeError) as excinfo:
        transcribe(engine, tmp_path)

    assert not isinstance(excinfo.value, AppError)


# --- the engine: a crash is a permanent failure, not a transient one ---------

# Verbatim from the failing run — everything the API had to go on. There is no
# traceback, no allocator message and no exhaustion wording anywhere in it: the
# interpreter was killed mid-instruction, so the only diagnosis is the number.
ACCESS_VIOLATION_FAILURE = """Plain Text 1B transcription failed with exit code 3221225477.
OneLogger: Setting error_handling_strategy to DISABLE_QUIETLY_AND_REPORT_METRIC_ERROR for rank (rank=0) with OneLogger disabled. To override: explicitly set error_handling_strategy parameter.
No exporters were provided. This means that no telemetry data will be collected.
`torch_dtype` is deprecated! Use `dtype` instead!"""


def test_the_production_crash_code_is_recognised() -> None:
    reason = native_crash_reason(ACCESS_VIOLATION_FAILURE)

    assert reason is not None
    assert "0xC0000005" in reason


def test_a_signal_death_is_recognised_too() -> None:
    # The Linux equivalent of the same shortage: the OOM killer's SIGKILL is
    # reported as a negative exit code and is just as permanent.
    assert native_crash_reason("whisperx failed with exit code -9.") == FATAL_EXIT_CODES[-9]
    assert native_crash_reason("x failed with exit code -11.") == FATAL_EXIT_CODES[-11]


def test_an_ordinary_exit_code_is_not_a_crash() -> None:
    # A script that exited 1 ran its own handlers and said why; retrying it can
    # still help, so it must keep its plain RuntimeError and its attempts.
    assert native_crash_reason("Plain Text 1B transcription failed with exit code 1.\nSyntaxError") is None
    assert native_crash_reason("Plain Text 1B transcription failed with exit code 5.") is None
    assert native_crash_reason("no exit code here") is None


def test_a_native_crash_becomes_a_typed_resource_error(tmp_path: Path) -> None:
    # Before this the crash was a plain RuntimeError: the queue retried it three
    # times, each attempt a ~40s model load that died identically, and then
    # failed the session with three lines of toolkit telemetry.
    engine, _, _ = build_with_failure(tmp_path, ACCESS_VIOLATION_FAILURE)

    with pytest.raises(TranscriptionResourceError) as excinfo:
        transcribe(engine, tmp_path)

    message = excinfo.value.message
    assert "example/plain-text-1b" in message
    assert "0xC0000005" in message
    assert "WhisperX" in message
    assert excinfo.value.retryable is False


def test_the_crash_message_names_the_code_it_was_given() -> None:
    message = native_crash_message("example/plain-text-1b", FATAL_EXIT_CODES[3221225477])

    assert "example/plain-text-1b" in message
    assert "access violation" in message
    assert "pagefile" in message


def test_a_crashed_run_is_never_retried() -> None:
    assert is_retryable_failure(TranscriptionResourceError(native_crash_message("m", "0xC0000005"))) is False


def test_the_message_keeps_the_line_that_diagnosed_it() -> None:
    message = memory_failure_message("example/plain-text-1b", PAGING_FILE_TRACEBACK)

    assert "os error 1455" in message
    assert is_memory_exhaustion(PAGING_FILE_TRACEBACK) is True
    assert is_memory_exhaustion("ffprobe: no such file") is False


# --- the queue: a permanent failure is not retried ---------------------------


def test_a_resource_failure_is_never_retried() -> None:
    # Three attempts at a model the machine cannot hold cost three model loads
    # and delay the error the operator has to act on.
    assert is_retryable_failure(TranscriptionResourceError("no memory")) is False
    assert is_retryable_failure(EmptyTranscriptError("no speech")) is False
    # The default reading is unchanged: a 5xx is still worth another attempt.
    assert is_retryable_failure(AppError("upstream exploded", status_code=500)) is True
    assert is_retryable_failure(RuntimeError("ffmpeg died")) is True


def test_a_resource_failure_reports_itself_as_a_server_shortage() -> None:
    error = TranscriptionResourceError("no memory")

    assert error.status_code == 507
    assert error.retryable is False


# --- the router: the session finishes on another engine ----------------------


class ResourceStarvedEngine(RecordingEngine):
    """An engine this host cannot run."""

    descriptor = replace(RecordingEngine.descriptor, id="starved", label="Starved Engine")

    async def transcribe(self, request: TranscriptionRequest) -> TranscriptionResult:
        raise TranscriptionResourceError("This machine does not have enough memory to load starved-model.")


class UnavailableEngine(RecordingEngine):
    descriptor = replace(RecordingEngine.descriptor, id="unavailable", label="Unavailable Engine")

    async def availability(self) -> EngineAvailability:
        return EngineAvailability(False, "not installed")


def run_router(tmp_path: Path, engines: dict[str, Any], selected: str, default_engine_id: str):
    router, events = build_router(
        tmp_path,
        StubAppSettings(selected, {"batchSize": 4}),
        transcription_engine=default_engine_id,
    )
    router.engines = engines
    session = {"id": "session-1", "corpus": {"terms": []}}
    audio_info = {"absolutePath": str(tmp_path / "session-1.mp3"), "fileName": "session-1.mp3"}
    return router, events, session, audio_info


def test_a_starved_engine_hands_the_run_to_the_default_engine(tmp_path: Path) -> None:
    fallback = RecordingEngine()
    router, events, session, audio_info = run_router(
        tmp_path,
        {"starved": ResourceStarvedEngine(), "recording": fallback},
        selected="starved",
        default_engine_id="recording",
    )

    result = asyncio.run(router.transcribe(session, audio_info))

    assert result.engine_id == "recording"
    assert result.metadata["fallbackFrom"] == "starved"
    assert "not have enough memory" in result.metadata["fallbackReason"]
    assert len(fallback.requests) == 1
    messages = [payload.get("message", "") for _sid, event, payload in events.items if event == "log"]
    assert any("could not run here" in message for message in messages)
    assert any("Falling back to Recording Engine" in message for message in messages)


def test_the_fallback_runs_with_its_own_saved_options(tmp_path: Path) -> None:
    # The stored bag is keyed per engine: the failed engine's tuning must not
    # follow the run onto a different engine.
    fallback = RecordingEngine()
    router, _, session, audio_info = run_router(
        tmp_path,
        {"starved": ResourceStarvedEngine(), "recording": fallback},
        selected="starved",
        default_engine_id="recording",
    )

    asyncio.run(router.transcribe(session, audio_info))

    assert fallback.requests[0].options == fallback.resolve_options(None)


def test_no_fallback_hop_when_the_default_engine_is_the_one_that_failed(tmp_path: Path) -> None:
    router, _, session, audio_info = run_router(
        tmp_path,
        {"starved": ResourceStarvedEngine()},
        selected="starved",
        default_engine_id="starved",
    )

    with pytest.raises(TranscriptionResourceError):
        asyncio.run(router.transcribe(session, audio_info))


def test_an_unavailable_fallback_surfaces_the_original_failure(tmp_path: Path) -> None:
    router, _, session, audio_info = run_router(
        tmp_path,
        {"starved": ResourceStarvedEngine(), "unavailable": UnavailableEngine()},
        selected="starved",
        default_engine_id="unavailable",
    )

    with pytest.raises(TranscriptionResourceError, match="enough memory"):
        asyncio.run(router.transcribe(session, audio_info))


def test_other_engine_failures_are_not_second_guessed(tmp_path: Path) -> None:
    # Only a host-capacity failure earns a second engine. A crash, a bad
    # checkpoint or a corrupt recording would fail identically on the fallback
    # and must reach the operator as itself.
    class CrashingEngine(RecordingEngine):
        async def transcribe(self, request: TranscriptionRequest) -> TranscriptionResult:
            raise RuntimeError("whisperx segfaulted")

    fallback = RecordingEngine()
    router, _, session, audio_info = run_router(
        tmp_path,
        {"crashing": CrashingEngine(), "recording": fallback},
        selected="crashing",
        default_engine_id="recording",
    )

    with pytest.raises(RuntimeError, match="segfaulted"):
        asyncio.run(router.transcribe(session, audio_info))

    assert fallback.requests == []
