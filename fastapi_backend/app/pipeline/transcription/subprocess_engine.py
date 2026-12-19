"""Base for engines whose model runs in a Python subprocess.

A speech model brings its own torch, CUDA and toolkit versions, and none of
them belong inside the API process. So each one is a script in ``scripts/``
that follows the contract in ``scripts/transcription_script.py`` and runs in
whichever interpreter holds its packages: the backend's own environment, or one
built for that model alone under ``engines/<name>/``.

Everything around the model is the same for all of them and lives here: the
availability probe, the weight download, the classification of a run that died
of memory, live progress, the separate pyannote pass for a model that cannot
label speakers, and the WhisperX-shaped artefacts the rest of the pipeline
reads.

Adding a model is a script, a subclass that fills in the fields below, and one
line in ``registry.py``. A script that times its words returns ``words`` instead
of ``segments`` and gets speaker labels per word without further code.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from time import monotonic
from typing import Any

from app.core.config import Settings
from app.core.exceptions import (
    EmptyTranscriptError,
    TranscriptionEngineUnavailableError,
    TranscriptionResourceError,
)
from app.core.json_utils import extract_json_object
from app.core.process import CommandRunner
from app.pipeline.media import MediaPipeline
from app.pipeline.progress_tracker import ProgressTracker
from app.pipeline.transcription.base import (
    EngineAvailability,
    PrefetchResult,
    TranscriptionEngine,
    TranscriptionRequest,
    TranscriptionResult,
)
from app.pipeline.transcription.diarization import PyannoteDiarizer, assign_speakers, segments_from_words
from app.pipeline.transcription.subtitles import build_srt_text, convert_srt_text_to_vtt_text
from app.services.event_service import EventService

# The script reports one counter over the chunk loop; the tail is the
# diarisation and subtitle work done here afterwards.
TRANSCRIBE_PROGRESS_SPAN = ((0.0, 80.0),)
DIARIZATION_PROGRESS = 90.0

# Printed by scripts/transcription_script.py when the checkpoint would not fit
# on any device. The raw signatures below are the safety net for an exhaustion
# that kills the interpreter before it reaches that handler — a native
# allocator abort, or an import that dies loading its own weights.
INSUFFICIENT_MEMORY_TOKEN = "insufficient-memory:"
_MEMORY_ERROR_SIGNATURES = (
    INSUFFICIENT_MEMORY_TOKEN,
    "paging file is too small",
    "os error 1455",
    "winerror 1455",
    "cannot allocate memory",
    "not enough memory",
    "out of memory",
    "bad_alloc",
)

# Exit codes that mean the operating system killed the interpreter, so no
# Python handler in the script ever ran and stderr holds only whatever the
# toolkit had already printed. Windows reports an NTSTATUS as an unsigned exit
# code; POSIX reports a signal as a negative one, and the Linux OOM killer's
# SIGKILL belongs here for exactly the same reason as the access violation.
#
# The access violation is the one this table was written for: with the commit
# limit exhausted, torch's CPU allocator writes to a buffer Windows never gave
# it, inside ``torch.nn.Linear.__init__`` while a model is being
# built. It is fatal, it is silent, and it is identical on every attempt.
FATAL_EXIT_CODES = {
    3221225477: "0xC0000005 access violation",
    3221225495: "0xC0000017 no memory available",
    3221225725: "0xC00000FD stack overflow",
    3221226505: "0xC0000409 stack buffer overrun",
    -4: "SIGILL",
    -6: "SIGABRT",
    -9: "SIGKILL (killed by the OS, typically the out-of-memory killer)",
    -11: "SIGSEGV",
}
_EXIT_CODE_PATTERN = re.compile(r"failed with exit code (-?\d+)")

# The script exits with this when its toolkit cannot be imported. The
# availability probe normally catches that first, but its answer is cached for
# AVAILABILITY_CACHE_SECONDS, so an environment rebuilt between the probe and
# the run still reaches here — and must read as "not installed" rather than as
# a failure worth three retries.
EXIT_NOT_INSTALLED = 3
# ...and with this when the weights are neither cached nor downloadable.
EXIT_DOWNLOAD_FAILED = 4

# How long an availability answer is reused. Long enough that polling the
# settings screen does not start an interpreter per request, short enough that
# installing the toolkit is noticed without restarting the API.
AVAILABILITY_CACHE_SECONDS = 60.0


def is_memory_exhaustion(text: str) -> bool:
    """Whether a failed subprocess died of memory rather than of anything else.

    The subprocess normally classifies itself and prints one token; this reads
    the whole captured output so an unclassified crash — the allocator aborting
    inside a C++ extension, a traceback the script never got to catch — is still
    recognised for what it is.
    """
    lowered = str(text or "").lower()
    return any(signature in lowered for signature in _MEMORY_ERROR_SIGNATURES)


def subprocess_exit_code(text: str) -> int | None:
    """The exit code named in a runner failure, or ``None`` if there is none."""
    match = _EXIT_CODE_PATTERN.search(str(text or ""))
    return int(match.group(1)) if match is not None else None


def native_crash_reason(text: str) -> str | None:
    """The fatal exit code in a runner failure, named, or ``None``.

    A crashed subprocess is not a failed one: it produced no diagnosis, and the
    only signal is the number the runner puts in its message. Without reading
    it the queue sees a plain ``RuntimeError``, spends every attempt on a
    ~40-second model load that dies the same way, and finally buries the
    session under three lines of toolkit telemetry that explain nothing.
    """
    code = subprocess_exit_code(text)
    return None if code is None else FATAL_EXIT_CODES.get(code)


def native_crash_message(model: str, reason: str) -> str:
    """One operator-facing sentence for a subprocess the OS killed."""
    return (
        f"Loading {model} crashed the transcription subprocess ({reason}); it was killed by the "
        "operating system before it could report anything. On Windows this is almost always the "
        "commit limit: the checkpoint needs several gigabytes of RAM plus pagefile, and when the "
        "charge is refused the allocator faults instead of raising. Raise the pagefile, free "
        "memory, or select the WhisperX engine in Settings, which loads a much smaller model. "
        "The subprocess writes the crashing Python stack to its log, which names the module that "
        "was being built when it died."
    )


def memory_failure_message(model: str, text: str) -> str:
    """One operator-facing sentence, plus the line that actually diagnosed it.

    The raw failure is a hundred lines of toolkit, huggingface_hub and
    safetensors frames ending in one meaningful ``OSError``. That line is kept;
    the frames are not, because they name nothing the operator can change.
    """
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    cause = next(
        (
            line.split(INSUFFICIENT_MEMORY_TOKEN, 1)[-1].strip() if INSUFFICIENT_MEMORY_TOKEN in line else line
            for line in reversed(lines)
            if is_memory_exhaustion(line)
        ),
        "",
    )
    detail = f" ({cause})" if cause else ""
    return (
        f"This machine does not have enough memory to load {model}{detail}. "
        "A checkpoint of this size needs several gigabytes of free RAM or VRAM to read; on Windows "
        "the pagefile must be large enough to back it (a fixed or small pagefile fails with "
        "'The paging file is too small for this operation to complete'). "
        "Raise the pagefile, free memory, or select the WhisperX engine in Settings, "
        "which loads a much smaller model."
    )


class SubprocessEngine(TranscriptionEngine):
    """Subclasses set the fields, ``model_arguments`` and the interpreter."""

    # ``schema`` of the JSON document the script writes.
    schema: str
    # What ``--check`` prints when the toolkit is importable.
    ready_token: str
    # Shown in Settings when it is not, and in the failure of a run that
    # found it gone.
    not_installed_reason: str
    # True when the weights are gated on HuggingFace. A model that is not gated
    # never sees the deployment's token.
    needs_hf_token: bool = False
    # ``WHISPERX_LANGUAGE`` values the model takes. Empty means any.
    languages: frozenset[str] = frozenset()

    def __init__(
        self,
        settings: Settings,
        runner: CommandRunner,
        events: EventService,
        media: MediaPipeline,
        diarizer: PyannoteDiarizer,
    ) -> None:
        self.settings = settings
        self.runner = runner
        self.events = events
        self.media = media
        self.diarizer = diarizer
        self._availability_cache: EngineAvailability | None = None
        self._availability_expires_at = 0.0

    # --- what a subclass supplies ------------------------------------------

    @property
    def script_path(self) -> Path:
        raise NotImplementedError

    @property
    def python_bin(self) -> str:
        """The interpreter that holds this model's packages."""
        return self.settings.scorer_python_bin

    @property
    def audio_filters(self) -> str:
        """ffmpeg filter chain applied to the WAV this model hears."""
        return "highpass=f=80"

    def model_arguments(self, options: dict[str, Any]) -> list[str]:
        """Script flags for this engine's own options (not audio, output,
        model or language, which every script takes)."""
        raise NotImplementedError

    def run_metadata(self, options: dict[str, Any]) -> dict[str, Any]:
        """Options worth recording on the pipeline step."""
        return {}

    # --- availability and weights ------------------------------------------

    def _model_env(self) -> dict[str, str]:
        return self.diarizer.python_env() if self.needs_hf_token else self.settings.subprocess_env()

    def _interpreter_missing(self) -> bool:
        python = Path(self.python_bin)
        return python.is_absolute() and not python.exists()

    def _not_installed_message(self) -> str:
        return (
            f"{self.descriptor.label} ({self.descriptor.id}) cannot run in this deployment: "
            f"{self.not_installed_reason} {self.descriptor.requirements} "
            "Or select another engine in Settings."
        )

    async def availability(self) -> EngineAvailability:
        """Report installability without importing the model into this process.

        The script's presence is checked directly; the toolkit is checked in
        the interpreter that would run it. The answer is cached briefly because
        the settings screen asks on every load and each check costs an
        interpreter start — but not for the process's lifetime, so installing
        the toolkit takes effect without a restart.
        """
        now = monotonic()
        if self._availability_cache is not None and now < self._availability_expires_at:
            return self._availability_cache
        availability = await self._probe_availability()
        self._availability_cache = availability
        self._availability_expires_at = now + AVAILABILITY_CACHE_SECONDS
        return availability

    async def _probe_availability(self) -> EngineAvailability:
        if not self.script_path.exists():
            return EngineAvailability(False, f"Transcription script missing at {self.script_path}.")
        language = self.settings.whisperx_language or "en"
        if self.languages and language not in self.languages:
            return EngineAvailability(False, f"It cannot transcribe '{language}' (WHISPERX_LANGUAGE).")
        if self._interpreter_missing():
            return EngineAvailability(False, self.not_installed_reason)
        try:
            result = await self.runner.run(
                self.python_bin,
                [str(self.script_path), "--check"],
                f"{self.descriptor.label} availability check",
                env=self.settings.subprocess_env(),
            )
        except Exception as error:  # a missing interpreter is an answer, not a crash
            return EngineAvailability(False, f"Could not run the availability check: {error}")
        if self.ready_token in str(result.stdout or ""):
            return EngineAvailability(True)
        return EngineAvailability(False, self.not_installed_reason)

    async def prefetch(self, options: dict[str, Any] | None = None) -> PrefetchResult:
        """Cache the checkpoint before anyone asks for a transcript.

        Only downloads — the model is never constructed here, so startup claims
        no GPU memory. Already-cached files make this a fast no-op, which is why
        it can run on every boot.
        """
        availability = await self.availability()
        if not availability.available:
            return PrefetchResult(False, availability.reason)
        model = str((options or self.default_options())["model"])
        try:
            result = await self.runner.run(
                self.python_bin,
                [str(self.script_path), "--download", "--model", model],
                f"{self.descriptor.label} weight download",
                env=self._model_env(),
                # A cold multi-gigabyte download on a slow link outlasts the
                # default watchdog, and killing it halfway wastes everything
                # fetched.
                timeout_seconds=None,
            )
        except Exception as error:
            return PrefetchResult(False, f"Could not download {model}: {error}")
        if "model-ready" in str(result.stdout or ""):
            return PrefetchResult(True, f"{model} is cached and ready.")
        return PrefetchResult(False, f"{model} was not cached; it will download on the first run.")

    # --- one run -----------------------------------------------------------

    async def transcribe(self, request: TranscriptionRequest) -> TranscriptionResult:
        options = request.options
        model = str(options.get("model") or self.default_options()["model"])
        request.output_dir.mkdir(parents=True, exist_ok=True)
        audio_path = await self.media.prepare_transcription_wav(
            {"fileName": request.audio_file_name, "absolutePath": str(request.audio_path)},
            self.audio_filters,
        )

        payload = await self._run_model(request, model, audio_path)
        words = _objects(payload.get("words"))
        segments = _objects(payload.get("segments"))
        if not words and not segments:
            raise EmptyTranscriptError(
                f"{self.descriptor.label} produced no speech segments. The recording may be silent, "
                "or its audio track failed to extract."
            )

        turns: list[dict[str, Any]] = []
        if options.get("diarize", True):
            turns = await self._speaker_turns(request, audio_path)
        if words:
            segments = await asyncio.to_thread(segments_from_words, words, turns)
            labelled = sum(1 for segment in segments if segment.get("speaker"))
        else:
            labelled = await asyncio.to_thread(assign_speakers, segments, turns)
        if turns:
            await self._log(
                request,
                "diarization",
                f"Assigned speakers to {labelled}/{len(segments)} segment(s) from {len(turns)} turn(s).",
            )

        json_path, srt_path, vtt_path = await asyncio.to_thread(self._write_artifacts, request, segments, model)
        return TranscriptionResult(
            json_path=json_path,
            srt_path=srt_path,
            vtt_path=vtt_path,
            engine_id=self.descriptor.id,
            model=model,
            diarized=labelled > 0,
            metadata={
                **self.run_metadata(options),
                "segmentCount": len(segments),
                "diarized": labelled > 0,
            },
        )

    async def _log(self, request: TranscriptionRequest, source: str, message: str) -> None:
        await self.events.publish(request.session_id, "log", {"source": source, "message": message})

    async def _run_model(
        self, request: TranscriptionRequest, model: str, audio_path: Path
    ) -> dict[str, Any]:
        output_path = request.output_dir / f"{request.output_base_name}.{self.descriptor.id}.json"
        # A leftover from an earlier attempt must never pass for this run's output.
        output_path.unlink(missing_ok=True)
        args = [
            str(self.script_path),
            "--audio",
            str(audio_path),
            "--output",
            str(output_path),
            "--model",
            model,
            "--language",
            request.language or "en",
            *self.model_arguments(request.options),
        ]
        await self._log(request, self.descriptor.id, f"{self.python_bin} {' '.join(args)}")
        try:
            await self.runner.run(
                self.python_bin,
                args,
                f"{self.descriptor.label} transcription",
                env=self._model_env(),
                on_output=self._build_output_handler(request),
            )
        except Exception as error:
            # A host that cannot hold the checkpoint fails the same way on every
            # attempt, so it is raised as a typed, non-retryable error the queue
            # will not spend the job's remaining attempts on. Everything else
            # keeps its original exception and its retry.
            if is_memory_exhaustion(str(error)):
                raise TranscriptionResourceError(memory_failure_message(model, str(error))) from error
            if subprocess_exit_code(str(error)) == EXIT_NOT_INSTALLED or self._interpreter_missing():
                raise TranscriptionEngineUnavailableError(self._not_installed_message()) from error
            if subprocess_exit_code(str(error)) == EXIT_DOWNLOAD_FAILED:
                raise TranscriptionEngineUnavailableError(
                    f"{self.descriptor.label} cannot run in this deployment: its weights ({model}) are not on "
                    "this machine and could not be downloaded. Connect it to the internet once, or select "
                    "another engine in Settings."
                ) from error
            crash_reason = native_crash_reason(str(error))
            if crash_reason is not None:
                raise TranscriptionResourceError(native_crash_message(model, crash_reason)) from error
            raise
        if not output_path.exists():
            raise RuntimeError(f"{self.descriptor.label} transcription produced no output file.")
        payload = await asyncio.to_thread(
            lambda: extract_json_object(output_path.read_text(encoding="utf-8"))
        )
        if str(payload.get("schema") or "") != self.schema:
            raise RuntimeError(f"{self.descriptor.label} output had an unexpected schema.")
        return payload

    def _build_output_handler(self, request: TranscriptionRequest):
        tracker = ProgressTracker(phase_spans=TRANSCRIBE_PROGRESS_SPAN)

        async def handle(stream: str, text: str) -> None:
            await self._log(request, f"{self.descriptor.id}-{stream}", text)
            percent = tracker.update(text)
            if percent is None:
                return
            await self.events.publish(
                request.session_id,
                "progress",
                {"step": "transcription", "percent": percent},
            )
            if request.on_progress is not None:
                await request.on_progress(percent)

        return handle

    async def _speaker_turns(self, request: TranscriptionRequest, audio_path: Path) -> list[dict[str, Any]]:
        """Who spoke when, or nothing and a log line that says why.

        Best-effort by design: a diarisation failure must not throw away a
        good transcription. The transcript proceeds with SPEAKER_UNKNOWN, and
        the run is marked as undiarised so the operator can see why the
        scorers had no speaker structure to read.
        """
        try:
            turns = await self.diarizer.run(
                request.session_id,
                audio_path,
                request.output_dir / f"{request.output_base_name}.speakers.json",
                min_speakers=request.min_speakers,
                max_speakers=request.max_speakers,
            )
        except Exception as error:
            await self._log(
                request,
                "diarization",
                f"Speaker diarization failed ({error}); the transcript keeps unlabelled speakers.",
            )
            return []
        if request.on_progress is not None:
            await request.on_progress(DIARIZATION_PROGRESS)
        return turns

    def _write_artifacts(
        self, request: TranscriptionRequest, segments: list[dict[str, Any]], model: str
    ) -> tuple[Path, Path, Path]:
        """Persist the raw transcript plus the subtitles, WhisperX-style.

        The JSON deliberately matches WhisperX's raw output shape — the
        pipeline's normaliser, empty-transcript guard and artifact cache all
        read it — with an added ``engine`` marker so one engine never resumes
        from another's artifact.
        """
        json_path = request.output_dir / f"{request.output_base_name}.json"
        payload = {
            "engine": self.descriptor.id,
            "model": model,
            "language": request.language or "en",
            "segments": segments,
        }
        json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        srt_path = request.output_dir / f"{request.output_base_name}.srt"
        srt_text = build_srt_text(segments)
        srt_path.write_text(srt_text, encoding="utf-8")
        vtt_path = request.output_dir / f"{request.output_base_name}.vtt"
        vtt_path.write_text(convert_srt_text_to_vtt_text(srt_text), encoding="utf-8")
        return json_path, srt_path, vtt_path


def _objects(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []
