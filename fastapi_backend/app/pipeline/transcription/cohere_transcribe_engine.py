"""Cohere Transcribe 2.0 engine.

``scripts/cohere_transcribe.py`` returns every word with its own start and end,
so speakers are assigned per word (``segments_from_words``). The model needs a
newer ``transformers`` than WhisperX can live with, so it runs in an
environment of its own, ``engines/cohere-transcribe``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.pipeline.transcription.base import (
    EngineCapabilities,
    EngineDescriptor,
    ParameterSpec,
    ParameterType,
    require_text,
)
from app.pipeline.transcription.subprocess_engine import SubprocessEngine

ENGINE_ID = "cohere-transcribe"
PROJECT = "cohere-transcribe"

DESCRIPTOR = EngineDescriptor(
    id=ENGINE_ID,
    label="Cohere Transcribe 2.0",
    vendor="Cohere Labs",
    description=(
        "Open speech model that times every word and can keep the fillers and repetitions a "
        "speaker actually said. This pipeline adds a pyannote diarisation pass and labels the "
        "student and the simulated patient word by word."
    ),
    capabilities=EngineCapabilities(
        diarization=False,
        word_timestamps=True,
        subtitles=False,
        progress=True,
    ),
    parameters=(
        ParameterSpec(
            name="model",
            label="Model",
            type=ParameterType.STRING,
            default="CohereLabs/cohere-transcribe-2.0",
            help="HuggingFace id of the checkpoint, or a folder that holds it.",
            # Names a HuggingFace repo or a local path the server loads.
            deployment_scoped=True,
            check=require_text,
        ),
        ParameterSpec(
            name="transcriptMode",
            label="Transcript style",
            type=ParameterType.ENUM,
            default="verbatim",
            options=("verbatim", "clean"),
            help="verbatim keeps fillers, repetitions and false starts. clean leaves them out.",
        ),
        ParameterSpec(
            name="batchSize",
            label="Batch size",
            type=ParameterType.INTEGER,
            default=4,
            minimum=1,
            maximum=32,
            help="Stretches of audio decoded together. Lower it on a card with less than 8 GB.",
        ),
        ParameterSpec(
            name="device",
            label="Device",
            type=ParameterType.ENUM,
            default="auto",
            options=("auto", "cuda", "cpu"),
            help="auto uses CUDA when it is available and falls back to CPU.",
        ),
        ParameterSpec(
            name="diarize",
            label="Label speakers",
            type=ParameterType.BOOLEAN,
            default=True,
            help="Runs pyannote separately and gives each word the speaker heard at that moment. Turning this off leaves every line unattributed, which the scorers cannot interpret.",
        ),
    ),
    requirements=(
        f"Needs its own environment: uv sync --frozen --project engines/{PROJECT}. "
        "The checkpoint is downloaded into the HuggingFace cache at backend startup when this "
        "engine is selected, and on first run otherwise."
    ),
)


class CohereTranscribeEngine(SubprocessEngine):
    descriptor = DESCRIPTOR
    schema = "cohere-words-v1"
    ready_token = "cohere-ready"
    # From the checkpoint's own chat_template.jinja, which refuses any other.
    languages = frozenset("ar de el en es fr it ja ko nl pl pt vi zh".split())
    not_installed_reason = f"Its environment (engines/{PROJECT}) is not installed, or not completely."

    @property
    def script_path(self) -> Path:
        return self.settings.transcription_script_path("cohere")

    @property
    def python_bin(self) -> str:
        return self.settings.cohere_python_bin or self.settings.engine_python_bin(PROJECT)

    def model_arguments(self, options: dict[str, Any]) -> list[str]:
        return [
            "--transcript-mode",
            str(options["transcriptMode"]),
            "--batch-size",
            str(options["batchSize"]),
            "--device",
            str(options["device"]),
        ]

    def run_metadata(self, options: dict[str, Any]) -> dict[str, Any]:
        return {"transcriptMode": options["transcriptMode"], "batchSize": options["batchSize"]}
