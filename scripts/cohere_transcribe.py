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
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from transcription_script import add_common_arguments, report_progress, run_script

# A refused commit on Windows kills the interpreter before any handler runs;
# the crashing stack on stderr is then the only evidence.
faulthandler.enable()

# transformers would otherwise fetch and run optional GPU kernels from the hub.
os.environ["USE_HUB_KERNELS"] = "0"

SCHEMA = "cohere-words-v1"
SAMPLE_RATE = 16000
FRAME_SECONDS = 0.01  # one step of the model's attention mask
# Written without spaces, so a "word" is whatever the aligner timed.
UNSPACED_LANGUAGES = frozenset({"zh", "ja"})


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Transcribe audio with Cohere Transcribe.")
    add_common_arguments(parser)
    parser.add_argument("--model", default="CohereLabs/cohere-transcribe-2.0")
    parser.add_argument("--transcript-mode", default="verbatim", choices=["verbatim", "clean"])
    parser.add_argument("--batch-size", type=int, default=4)
    parser.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    return parser.parse_args(argv)


def installed() -> bool:
    """Whether this interpreter's transformers knows the model. Imports nothing heavy."""
    return (
        importlib.util.find_spec("torch") is not None
        and importlib.util.find_spec("torchaudio") is not None
        and importlib.util.find_spec("transformers") is not None
        and importlib.util.find_spec("transformers.models.cohere_asr_v2") is not None
    )


def download_model(model: str) -> str:
    """The checkpoint's folder on disk, fetched first if it is not there."""
    if Path(model).is_dir():
        return model
    from huggingface_hub import snapshot_download

    return snapshot_download(repo_id=model)


def cached_model(model: str) -> str:
    """As ``download_model``, but a cached copy is used without asking the hub."""
    if Path(model).is_dir():
        return model
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    try:
        return snapshot_download(repo_id=model, local_files_only=True)
    except LocalEntryNotFoundError:
        return download_model(model)


def timed_words(
    text: str, chunks: list[dict[str, Any]], start: float, end: float, language: str
) -> list[dict[str, Any]]:
    """Every word of one stretch of audio, each with a start and an end.

    ``chunks`` are the aligner's ``{"text", "timestamp"}``, in seconds from
    ``start``. It leaves out what it cannot time: a lone symbol, or every word
    of a stretch spoken too fast. Those words were still said, so they are put
    back and share the time between their timed neighbours evenly.
    """
    times = [(start + chunk["timestamp"][0], start + chunk["timestamp"][1]) for chunk in chunks]
    aligned = [chunk["text"] for chunk in chunks]
    words = aligned if language in UNSPACED_LANGUAGES else text.split()
    spans: list[tuple[float, float] | None] = [None] * len(words)
    for at, source, size in SequenceMatcher(None, words, aligned, autojunk=False).get_matching_blocks():
        spans[at : at + size] = times[source : source + size]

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
        step = (right - left) / (stop - index)
        for offset in range(stop - index):
            spans[index + offset] = (left + offset * step, left + (offset + 1) * step)
        index = stop
    return [
        {"text": word, "start": round(span[0], 2), "end": round(span[1], 2)} for word, span in zip(words, spans)
    ]


def load(model_path: str, device: str) -> tuple[Any, Any]:
    import torch
    from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

    # From the folder, never from the repo id: without a network, transformers
    # cannot find the alignment tokenizer's subfolder by id and silently uses
    # the text tokenizer instead, which scrambles every word time.
    processor = AutoProcessor.from_pretrained(model_path)
    if len(processor.alignment_tokenizer) == len(processor.tokenizer):
        raise RuntimeError("The checkpoint's alignment tokenizer did not load, so no word time would be right.")
    model = AutoModelForSpeechSeq2Seq.from_pretrained(
        model_path, device_map=device, dtype=torch.bfloat16 if device == "cuda" else torch.float32
    )
    return processor, model.eval()


def run(args: argparse.Namespace) -> int:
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
            words += timed_words(text, row["chunks"], clock, clock + seconds, args.language)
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
