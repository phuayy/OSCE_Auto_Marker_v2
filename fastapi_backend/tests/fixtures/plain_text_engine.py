"""The plainest engine ``SubprocessEngine`` can drive: text segments with no word
times, gated weights, the backend's own interpreter.

Cohere Transcribe is the opposite on each of those, so the base's other half is
tested through this one. It is also what the next model needs to fill in.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.pipeline.transcription.base import EngineCapabilities, EngineDescriptor, ParameterSpec, ParameterType
from app.pipeline.transcription.subprocess_engine import SubprocessEngine

MODEL = "example/plain-text-1b"
SCRIPT = "plain_text_transcribe.py"


class PlainTextEngine(SubprocessEngine):
    descriptor = EngineDescriptor(
        id="plain-text",
        label="Plain Text 1B",
        vendor="Example",
        description="Returns text and nothing else.",
        capabilities=EngineCapabilities(diarization=False, word_timestamps=False, subtitles=False, progress=True),
        parameters=(
            ParameterSpec(name="model", label="Model", type=ParameterType.STRING, default=MODEL),
            ParameterSpec(name="batchSize", label="Batch size", type=ParameterType.INTEGER, default=1),
            ParameterSpec(name="diarize", label="Label speakers", type=ParameterType.BOOLEAN, default=True),
        ),
        requirements="Needs its own environment: uv sync --frozen --project engines/plain-text.",
    )
    schema = "plain-text-v1"
    ready_token = "plain-ready"
    not_installed_reason = "Its environment is not installed."
    needs_hf_token = True

    @property
    def script_path(self) -> Path:
        return self.settings.transcription_script_path("plain_text")

    def model_arguments(self, options: dict[str, Any]) -> list[str]:
        return ["--batch-size", str(options["batchSize"])]
