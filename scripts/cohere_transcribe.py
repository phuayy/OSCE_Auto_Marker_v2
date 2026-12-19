"""Transcribe an audio file with Cohere Transcribe, with a time for every word.

Runs in its own environment, ``engines/cohere-transcribe``: the model needs a
``transformers`` release that WhisperX's dependencies exclude. Reads a 16 kHz
mono WAV, writes a JSON document of timed words. Speakers are not its job; the
backend labels the words from a separate diarisation pass.

Usage (with that environment's interpreter):
    python scripts/cohere_transcribe.py --audio in.wav --output out.json
    python scripts/cohere_transcribe.py --check      # dependency probe
    python scripts/cohere_transcribe.py --download   # cache the weights
"""
from __future__ import annotations

import argparse
import faulthandler
import importlib.util
import json
import os
from typing import Any

from transcription_script import (
    add_common_arguments,
    cached_model,
    download_model,
    importing_packages,
    report_progress,
    run_script,
)

# A refused commit on Windows kills the interpreter before any handler runs;
# the crashing stack on stderr is then the only evidence.
faulthandler.enable()

# transformers would otherwise fetch and run optional GPU kernels from the hub.
os.environ["USE_HUB_KERNELS"] = "0"

SCHEMA = "cohere-words-v1"
SAMPLE_RATE = 16000
FRAME_SECONDS = 0.01  # one step of the model's attention mask
PACKAGES = ("torch", "torchaudio", "transformers", "accelerate", "soundfile")
# The most time one word without a time of its own may be given. A lone symbol
# must not stretch over a pause and make it look like speech.
MAX_UNTIMED_WORD_SECONDS = 1.0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Transcribe audio with Cohere Transcribe.")
    add_common_arguments(parser)
    parser.add_argument("--model", default="CohereLabs/cohere-transcribe-2.0")
    parser.add_argument("--transcript-mode", default="verbatim", choices=["verbatim", "clean"])
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    return parser.parse_args(argv)


def installed() -> bool:
    """Whether everything a run imports is here. Imports nothing heavy."""
    return all(importlib.util.find_spec(package) for package in PACKAGES) and (
        importlib.util.find_spec("transformers.models.cohere_asr_v2") is not None
    )


def timed_words(
    text: str, chunks: list[dict[str, Any]], start: float, end: float
) -> list[dict[str, Any]]:
    """Every word of one stretch of audio, each with a start and an end.

    ``chunks`` are the aligner's ``{"text", "timestamp"}``, in seconds from
    ``start``. It leaves out what it cannot time: a lone symbol, or every word
    of a stretch spoken too fast. Those words were still said, so they are put
    back and share the time between their timed neighbours evenly, up to
    ``MAX_UNTIMED_WORD_SECONDS`` each.
    """
    # shortcut: Chinese and Japanese have no spaces, so a decoded stretch stays one line with one
    # speaker; split on characters, and join lines without spaces, if either is ever marked.
    words = text.split()
    spans: list[tuple[float, float] | None] = [None] * len(words)
    position = 0
    for chunk in chunks:
        # The aligner keeps the order, and a word it cannot time is left out everywhere, so a
        # chunk is always the next word that reads like it.
        if chunk["text"] in words[position:]:
            position = words.index(chunk["text"], position)
            spans[position] = (start + chunk["timestamp"][0], start + chunk["timestamp"][1])
            position += 1

    index = 0
    while index < len(words):
        if spans[index] is not None:
            index += 1
            continue
        stop = index
        while stop < len(words) and spans[stop] is None:
            stop += 1
        left = spans[index - 1][1] if index else start
        right = max(spans[stop][0] if stop < len(words) else end, left)
        step = min((right - left) / (stop - index), MAX_UNTIMED_WORD_SECONDS)
        for offset in range(stop - index):
            spans[index + offset] = (left + offset * step, left + (offset + 1) * step)
        index = stop
    return [
        {"text": word, "start": round(span[0], 2), "end": round(span[1], 2)} for word, span in zip(words, spans)
    ]


def load(model_path: str, device: str) -> tuple[Any, Any]:
    with importing_packages():
        import torch
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    # From the folder, never from the repo id: without a network, transformers
    # cannot find the alignment tokenizer's subfolder by id and silently uses
    # the text tokenizer instead, which scrambles every word time.
    processor = AutoProcessor.from_pretrained(model_path)
    if len(processor.alignment_tokenizer) == len(processor.tokenizer):
        raise RuntimeError("The checkpoint's alignment tokenizer did not load, so no word time would be right.")
    dtype = torch.float32
    if device == "cuda":
        # A T4, the cloud VM's second choice of card, only emulates bfloat16.
        dtype = torch.bfloat16 if torch.cuda.is_bf16_supported(including_emulation=False) else torch.float16
    model = AutoModelForSpeechSeq2Seq.from_pretrained(model_path, device_map=device, dtype=dtype)
    return processor, model.eval()


def run(args: argparse.Namespace) -> int:
    with importing_packages():
        import soundfile
        import torch

    audio, rate = soundfile.read(args.audio, dtype="float32")
    if rate != SAMPLE_RATE or audio.ndim != 1:
        raise RuntimeError(f"Expected {SAMPLE_RATE} Hz mono audio, got {rate} Hz with shape {audio.shape}.")

    device = args.device if args.device != "auto" else "cuda" if torch.cuda.is_available() else "cpu"
    print(f"Loading {args.model} on {device}...", flush=True)
    processor, model = load(cached_model(args.model), device)

    inputs = processor.apply_transcription_request(
        audio, language=args.language, transcript_mode=args.transcript_mode
    )
    inputs = {key: value for key, value in inputs.items() if key != "audio_chunk_index"}
    total = len(inputs["attention_mask"])
    batch_size = max(args.batch_size, 1)
    words: list[dict[str, Any]] = []
    clock = 0.0
    # In batches, because memory grows with the stretches decoded together: a
    # whole five-minute recording at once ran a 24 GB card's host out of it.
    for first in range(0, total, batch_size):
        batch = {key: value[first : first + batch_size].to(device) for key, value in inputs.items()}
        mask = batch["attention_mask"]
        with torch.inference_mode():
            output = model.generate(
                **{key: value.to(model.dtype) if value.is_floating_point() else value for key, value in batch.items()},
                return_alignment_logits=True,
            )
        texts = processor.decode(output.sequences, skip_special_tokens=True)
        aligned = processor.align_word_timestamps(texts, output.alignment_logits, mask, language=args.language)
        for text, row, seconds in zip(texts, aligned, (mask.sum(-1) * FRAME_SECONDS).tolist()):
            words += timed_words(text, row["chunks"], clock, clock + seconds)
            clock += seconds
        del output, batch, mask
        if device == "cuda":
            torch.cuda.empty_cache()
        report_progress(min(first + batch_size, total), total)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "model": args.model,
                "language": args.language,
                "device": device,
                "transcriptMode": args.transcript_mode,
                "durationSeconds": round(len(audio) / SAMPLE_RATE, 3),
                "words": words,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Wrote {len(words)} word(s) to {args.output}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    return run_script(
        parse_args(argv),
        name="cohere",
        installed=installed(),
        install_hint=(
            "Cohere Transcribe's packages are not installed in this environment. "
            "Install them with: uv sync --frozen --project engines/cohere-transcribe"
        ),
        download=download_model,
        transcribe=run,
    )


if __name__ == "__main__":
    raise SystemExit(main())
