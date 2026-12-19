"""NVIDIA Canary-Qwen 2.5B engine.

Canary-Qwen is a speech-augmented language model: it returns punctuated,
capitalised English text and nothing else — no speaker labels, no subtitles,
and (in the SALM inference path) no word timestamps. It also has a 40-second
training horizon, so ``scripts/canary_qwen_transcribe.py`` decodes a
consultation in overlapping windows and returns sentence-sized segments.
``SubprocessEngine`` supplies everything else.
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

ENGINE_ID = "canary-qwen"

DESCRIPTOR = EngineDescriptor(
    id=ENGINE_ID,
    label="Canary-Qwen 2.5B",
    vendor="NVIDIA",
    description=(
        "NVIDIA's speech-augmented language model — the most accurate open English ASR on "
        "the Open ASR leaderboard. It produces text only, so this pipeline adds a pyannote "
        "diarisation pass to label the student and the simulated patient."
    ),
    capabilities=EngineCapabilities(
        diarization=False,
        word_timestamps=False,
        subtitles=False,
        progress=True,
    ),
    parameters=(
        ParameterSpec(
            name="model",
            label="Model",
            type=ParameterType.STRING,
            default="nvidia/canary-qwen-2.5b",
            help="HuggingFace id of the NeMo SALM checkpoint.",
            # Names a HuggingFace repo or a local path the server loads.
            deployment_scoped=True,
            check=require_text,
        ),
        ParameterSpec(
            name="chunkSeconds",
            label="Chunk length (seconds)",
            type=ParameterType.FLOAT,
            default=30.0,
            minimum=5.0,
            maximum=40.0,
            help="Audio decoded per pass. The model was trained on segments up to 40s, and accuracy degrades beyond that.",
        ),
        ParameterSpec(
            name="overlapSeconds",
            label="Chunk overlap (seconds)",
            type=ParameterType.FLOAT,
            default=2.0,
            minimum=0.0,
            maximum=10.0,
            help="Audio shared between neighbouring chunks so a word spoken across a boundary is not lost.",
            advanced=True,
        ),
        ParameterSpec(
            name="batchSize",
            label="Batch size",
            type=ParameterType.INTEGER,
            default=1,
            minimum=1,
            maximum=32,
            help="Chunks decoded together. 1 is the safe setting on a 4-6 GB card.",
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
            name="dtype",
            label="Parameter precision",
            type=ParameterType.ENUM,
            default="auto",
            options=("auto", "bfloat16", "float16", "float32"),
            help=(
                "Precision the model is built in. auto is bfloat16, the precision the checkpoint is "
                "published in; float32 doubles the host memory the load needs and is only an escape "
                "hatch for a NeMo release that misbehaves in reduced precision."
            ),
            advanced=True,
        ),
        ParameterSpec(
            name="diarize",
            label="Label speakers",
            type=ParameterType.BOOLEAN,
            default=True,
            help="Runs pyannote separately and assigns each segment the speaker it overlaps most. Turning this off leaves every line unattributed, which the scorers cannot interpret.",
        ),
        ParameterSpec(
            name="prompt",
            label="Transcription prompt",
            type=ParameterType.STRING,
            default="Transcribe the following:",
            help="Instruction given to the model before the audio. Rarely needs changing.",
            advanced=True,
        ),
    ),
    requirements=(
        "Needs the optional NeMo toolkit in the backend environment: "
        "uv sync --group canary (a uv sync without that group removes it). "
        "The ~5 GB checkpoint is downloaded into the HuggingFace cache at backend startup "
        "when this engine is selected, and on first run otherwise."
    ),
)


class CanaryQwenEngine(SubprocessEngine):
    descriptor = DESCRIPTOR
    schema = "canary-segments-v1"
    ready_token = "nemo-ready"
    not_installed_reason = "The NeMo toolkit is not installed in the backend environment."
    # The checkpoint is gated on HuggingFace, so a run needs the token too, not
    # just the download that primes the cache.
    needs_hf_token = True

    @property
    def script_path(self) -> Path:
        return self.settings.transcription_script_path("canary_qwen")

    @property
    def audio_filters(self) -> str:
        return self.settings.canary_audio_filters

    def default_options(self) -> dict[str, Any]:
        settings = self.settings
        return {
            "model": settings.canary_model,
            "chunkSeconds": settings.canary_chunk_seconds,
            "overlapSeconds": settings.canary_overlap_seconds,
            "batchSize": settings.canary_batch_size,
            "device": settings.canary_device,
            "diarize": settings.canary_diarize,
            "prompt": settings.canary_prompt,
        }

    def model_arguments(self, options: dict[str, Any]) -> list[str]:
        return [
            "--chunk-seconds",
            str(options.get("chunkSeconds")),
            "--overlap-seconds",
            str(options.get("overlapSeconds")),
            "--batch-size",
            str(options.get("batchSize")),
            "--device",
            str(options.get("device") or "auto"),
            "--dtype",
            str(options.get("dtype") or "auto"),
            "--prompt",
            str(options.get("prompt") or self.settings.canary_prompt),
        ]

    def run_metadata(self, options: dict[str, Any]) -> dict[str, Any]:
        return {"chunkSeconds": options.get("chunkSeconds"), "batchSize": options.get("batchSize")}
