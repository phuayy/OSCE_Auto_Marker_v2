"""What every transcription subprocess has in common.

Each speech model runs as ``scripts/<model>_transcribe.py`` in an interpreter
of its own choosing, and ``SubprocessEngine`` in the backend drives them all
the same way. This module is the script side of that contract:

    --check      prints ``<name>-ready`` or ``<name>-missing``
    --download   caches the weights and prints ``model-ready <path>``
    --audio A --output O   transcribes A and writes one JSON document to O

Standard library only: it is imported by interpreters that share no packages.
"""
from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path

EXIT_USAGE = 2
EXIT_NOT_INSTALLED = 3
EXIT_DOWNLOAD_FAILED = 4
EXIT_INSUFFICIENT_MEMORY = 5
# The engine greps stderr for this token and turns the run into a typed,
# non-retryable failure instead of a 200-line traceback.
INSUFFICIENT_MEMORY_TOKEN = "insufficient-memory:"

# Substrings every allocator failure a script must survive prints somewhere
# in its message. Windows reports a commit-limit refusal as OS error 1455 with
# the "paging file" wording; Linux raises ENOMEM; torch has its own two.
_MEMORY_ERROR_SIGNATURES = (
    "paging file is too small",
    "os error 1455",
    "winerror 1455",
    "cannot allocate memory",
    "not enough memory",
    "out of memory",
    "insufficient memory",
    "bad_alloc",
)


class WeightsUnavailable(RuntimeError):
    """The checkpoint is not cached here and could not be downloaded."""


class InsufficientMemory(RuntimeError):
    """The checkpoint could not be loaded on this machine, on any device."""


def _exception_chain(error: BaseException, limit: int = 20) -> list[BaseException]:
    """``error`` and everything it was raised from or during, oldest last.

    Both links are followed. ``__cause__`` is an explicit ``raise ... from``;
    ``__context__`` is the exception that was already being handled — which is
    the one that matters here, because a library that catches a failure and
    re-raises its own summary sets only the implicit link.
    """
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(chain) < limit:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _is_memory_exhaustion_directly(error: BaseException) -> bool:
    if isinstance(error, MemoryError):
        return True
    if isinstance(error, OSError):
        if getattr(error, "winerror", None) == 1455 or error.errno == 12:
            return True
    text = f"{type(error).__name__}: {error}".lower()
    return any(signature in text for signature in _MEMORY_ERROR_SIGNATURES)


def is_memory_exhaustion(error: BaseException) -> bool:
    """Whether ``error`` is the host running out of memory rather than a bug.

    Matched by signature, not by type: safetensors surfaces the Windows commit
    limit as a bare ``OSError``, torch raises ``RuntimeError`` for both CUDA and
    CPU allocator failures, and the C++ allocator raises ``MemoryError``. What
    they share is the wording, so that is what is checked — plus the two error
    numbers that carry no wording at all (WinError 1455, ENOMEM).

    The whole chain is checked, not just the exception in hand, because the
    wording is routinely thrown away by the layer above. NeMo catches the
    ``MemoryError`` raised while reading the Qwen vocabulary and re-raises
    ``ValueError: Unable to instantiate HuggingFace AUTOTOKENIZER for
    Qwen/Qwen3-1.7B. Exception:`` — with an empty tail, because ``MemoryError``
    carries no message. Reading only that summary, the script concluded the
    checkpoint was broken and re-raised, losing both the diagnosis and the
    non-retryable exit code.
    """
    return any(_is_memory_exhaustion_directly(link) for link in _exception_chain(error))


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments ``SubprocessEngine`` passes to every script."""
    parser.add_argument("--check", action="store_true", help="Report whether the toolkit is importable, then exit.")
    parser.add_argument(
        "--download",
        action="store_true",
        help="Download the checkpoint into the HuggingFace cache, then exit. Already-cached files are reused.",
    )
    parser.add_argument("--audio", type=Path, help="Input audio file (16 kHz mono WAV).")
    parser.add_argument("--output", type=Path, help="Where to write the JSON result.")
    parser.add_argument("--language", default="en")


def download_model(model: str) -> str:
    """The checkpoint's folder on disk, fetched into the HuggingFace cache if
    it is not there. Nothing is loaded. ``model`` may be a local folder."""
    if Path(model).is_dir():
        return model
    from huggingface_hub import snapshot_download

    # Only an engine whose weights are gated is started with a token.
    return snapshot_download(repo_id=model, token=os.getenv("HF_TOKEN") or os.getenv("WHISPERX_HF_TOKEN") or None)


def cached_model(model: str) -> str:
    """As ``download_model``, but a cached copy is used without asking the hub,
    and a checkpoint this host cannot get raises ``WeightsUnavailable``."""
    if Path(model).is_dir():
        return model
    from huggingface_hub import snapshot_download

    try:
        return snapshot_download(repo_id=model, local_files_only=True)
    except Exception:  # not cached, or only partly
        pass
    try:
        return download_model(model)
    except Exception as error:
        raise WeightsUnavailable(f"{type(error).__name__}: {error}") from error


def report_progress(done: int, total: int) -> None:
    """Parsed by the engine's output handler into live step progress."""
    print(f"Progress: {(done / total) * 100:.2f}%...", flush=True)


def run_script(
    args: argparse.Namespace,
    *,
    name: str,
    installed: bool,
    install_hint: str,
    download: Callable[[str], str],
    transcribe: Callable[[argparse.Namespace], int],
) -> int:
    """Dispatch one invocation and turn its outcome into the shared exit codes."""
    if args.check:
        print(f"{name}-ready" if installed else f"{name}-missing", flush=True)
        return 0
    if not args.download and (args.audio is None or args.output is None):
        print("--audio and --output are required.", file=sys.stderr)
        return EXIT_USAGE
    if not installed:
        print(install_hint, file=sys.stderr, flush=True)
        return EXIT_NOT_INSTALLED
    if args.download:
        try:
            # The engine's prefetch greps for this exact token.
            print(f"model-ready {download(args.model)}", flush=True)
            return 0
        except Exception as error:  # offline, gated repo, bad id
            # Typed, because hub errors are sometimes raised with no message
            # and "download failed:" on its own diagnoses nothing.
            print(f"model-download-failed: {type(error).__name__}: {error}", file=sys.stderr)
            return EXIT_DOWNLOAD_FAILED
    try:
        return transcribe(args)
    except InsufficientMemory as error:
        # One line, one token, no traceback: the engine turns this into a typed
        # failure the queue will not waste attempts re-running.
        print(f"{INSUFFICIENT_MEMORY_TOKEN} {error}", file=sys.stderr, flush=True)
        return EXIT_INSUFFICIENT_MEMORY
    except WeightsUnavailable as error:
        print(f"model-download-failed: {error}", file=sys.stderr, flush=True)
        return EXIT_DOWNLOAD_FAILED
    except BaseException as error:  # noqa: BLE001 - classified, then re-raised
        if not is_memory_exhaustion(error):
            if not isinstance(error, ImportError):
                raise
            # A half-built environment passes the probe and stops here.
            print(f"{install_hint}\n{type(error).__name__}: {error}", file=sys.stderr, flush=True)
            return EXIT_NOT_INSTALLED
        # Exhaustion outside the load — a decode window, or an allocation the
        # toolkit makes on its own — reads the same to the operator and is just
        # as permanent on this host.
        print(f"{INSUFFICIENT_MEMORY_TOKEN} {type(error).__name__}: {error}", file=sys.stderr, flush=True)
        return EXIT_INSUFFICIENT_MEMORY
