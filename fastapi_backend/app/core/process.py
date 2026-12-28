from __future__ import annotations

import asyncio
import logging
import os
import contextlib
import signal
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.secret_box import redact_secrets
from app.core.subprocess_env import credentials_given, inherited_env


logger = logging.getLogger(__name__)

OutputCallback = Callable[[str, str], Awaitable[None] | None]

# Bound the captured stdout/stderr per stream so a chatty long-running process
# (e.g. WhisperX) cannot grow memory without limit. The most recent output is
# retained (the tail), where trailing JSON and error detail live. 5 MB is far
# larger than any scorer's JSON payload, so output parsing is unaffected.
_DEFAULT_MAX_CAPTURE_CHARS = 5_000_000

# Bound the list of in-flight output-callback futures; completed ones are pruned
# during the run instead of accumulating one-per-line until the process exits.
_DEFAULT_MAX_PENDING_CALLBACKS = 2_000

# Output/progress callbacks are observers. One that raises is logged, but only
# this many times per run: a callback that fails on every line of a chatty
# subprocess would otherwise log thousands of tracebacks.
_MAX_LOGGED_CALLBACK_ERRORS = 3

# Watchdog for a child that never exits. Deliberately generous — a CPU WhisperX
# run on a long recording legitimately takes hours — because its job is to end
# a *hung* process, not to bound a slow one. Without it a stuck child pins the
# job in "running" forever: no error, no retry, no recovery short of a restart.
_DEFAULT_TIMEOUT_SECONDS = 4 * 60 * 60

# Sentinel distinguishing "caller passed nothing" (use the default) from an
# explicit ``timeout_seconds=None`` (this command has no watchdog).
_UNSET_TIMEOUT: Any = object()


# Tells a script it was started here, with every credential it may hold already
# in its environment (scripts/env_loader.py then takes none from .env).
_SPAWNED_ENV = {"OSCE_SUBPROCESS": "1"}


@dataclass(frozen=True)
class CommandResult:
    stdout: str
    stderr: str


class CommandRunner:
    def __init__(
        self,
        cwd: Path,
        *,
        max_capture_chars: int = _DEFAULT_MAX_CAPTURE_CHARS,
        max_pending_callbacks: int = _DEFAULT_MAX_PENDING_CALLBACKS,
        default_timeout_seconds: float | None = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.cwd = cwd
        self.max_capture_chars = max(1, max_capture_chars)
        self.max_pending_callbacks = max(1, max_pending_callbacks)
        # None disables the watchdog entirely; anything <= 0 is read as None so
        # a misconfigured "0" cannot make every command time out instantly.
        self.default_timeout_seconds = (
            default_timeout_seconds if (default_timeout_seconds or 0) > 0 else None
        )

    async def run(
        self,
        command: str,
        args: list[str],
        label: str,
        *,
        env: dict[str, str] | None = None,
        on_output: OutputCallback | None = None,
        timeout_seconds: float | None = _UNSET_TIMEOUT,
    ) -> CommandResult:
        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []
        # Curated, not inherited in full — see core/subprocess_env.py. A
        # secret this process holds (DATABASE_URL, AUTH_SECRET, a provider API
        # key) reaches a subprocess only if the caller put it in `env`.
        process_env = {**inherited_env(), **_SPAWNED_ENV, **(env or {})}
        # What a child prints ends up in the job's error, the session, the log
        # and the event stream, so a credential it was given is masked as the
        # line is read: a traceback, a library's own message, WhisperX's
        # --hf_token in a usage error (the errors app.llm raises are clean
        # already). The stdout handed back may be a script's JSON, so only
        # values that are certainly credentials are masked in that.
        named, every = credentials_given(process_env, args)
        secrets = {"stdout": named, "stderr": every}
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        loop = asyncio.get_running_loop()
        started_at = time.monotonic()
        logger.info("▶ %s — starting (%s)", label, os.path.basename(str(command)))
        callback_futures: list[Future[None]] = []
        callback_lock = threading.Lock()
        process_holder: dict[str, subprocess.Popen[bytes]] = {}
        # Touched only on the event loop (inside ``invoke_callback``).
        callback_errors = {"count": 0}

        def submit_output(stream_name: str, text: str) -> None:
            if on_output is None:
                return

            async def invoke_callback() -> None:
                # An observer must never decide the run's result: an error in
                # it (a 409 from a session write, say) used to surface from the
                # final gather and fail a subprocess that had succeeded. Only
                # ``Exception`` is caught, so cancellation still propagates.
                try:
                    result = on_output(stream_name, text)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception as error:
                    callback_errors["count"] += 1
                    if callback_errors["count"] <= _MAX_LOGGED_CALLBACK_ERRORS:
                        logger.warning(
                            "%s — output callback failed (the run continues): %s",
                            label,
                            error,
                            exc_info=True,
                        )

            future = asyncio.run_coroutine_threadsafe(invoke_callback(), loop)
            with callback_lock:
                callback_futures.append(future)
                if len(callback_futures) > self.max_pending_callbacks:
                    # Prune already-delivered callbacks to bound memory; the
                    # remaining (in-flight) futures are still awaited at the end.
                    callback_futures[:] = [pending for pending in callback_futures if not pending.done()]

        def drain(stream, stream_name: str, chunks: list[str]) -> None:
            if stream is None:
                return
            # Per-stream local byte budget; each stream is drained by its own
            # thread with its own ``chunks`` list, so no locking is needed here.
            captured = 0
            while True:
                chunk = stream.readline()
                if not chunk:
                    break
                text = chunk.decode(errors="replace")
                if every:
                    text = redact_secrets(text, secrets[stream_name])
                chunks.append(text)
                captured += len(text)
                while captured > self.max_capture_chars and len(chunks) > 1:
                    captured -= len(chunks.pop(0))
                submit_output(stream_name, redact_secrets(text, every))

        def run_blocking() -> int:
            popen_kwargs: dict[str, Any] = dict(
                cwd=str(self.cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=process_env,
                creationflags=creationflags,
            )
            if os.name != "nt":
                # New session -> the child becomes its own process-group
                # leader, so `os.killpg` below reaches every grandchild it
                # spawns (ffmpeg under WhisperX, a scorer's own helpers) too,
                # not just the direct child `Popen` tracks.
                popen_kwargs["start_new_session"] = True
            try:
                proc = subprocess.Popen([command, *args], **popen_kwargs)
            except FileNotFoundError as error:
                windows_hint = (
                    " On Windows, restart VS Code/terminal after PATH changes or set the executable env var to an absolute path."
                    if os.name == "nt"
                    else ""
                )
                raise RuntimeError(f'{label} failed because "{command}" was not found in PATH.{windows_hint}') from error

            process_holder["process"] = proc
            drain_threads = [
                threading.Thread(target=drain, args=(proc.stdout, "stdout", stdout_chunks), daemon=True),
                threading.Thread(target=drain, args=(proc.stderr, "stderr", stderr_chunks), daemon=True),
            ]
            for thread in drain_threads:
                thread.start()
            exit_code = proc.wait()
            for thread in drain_threads:
                thread.join()
            return exit_code

        timeout = (
            self.default_timeout_seconds
            if timeout_seconds is _UNSET_TIMEOUT
            else (timeout_seconds if (timeout_seconds or 0) > 0 else None)
        )
        run_task = asyncio.create_task(asyncio.to_thread(run_blocking))
        try:
            exit_code = await (asyncio.wait_for(run_task, timeout) if timeout else run_task)
        except asyncio.TimeoutError:
            # A hung child is the failure mode with no other recovery: the job
            # would sit in "running" forever, holding a worker slot, with no
            # error to retry or report. Kill it and surface a real failure so
            # the queue's retry/fail path can take over.
            proc = process_holder.get("process")
            if proc is not None:
                await asyncio.to_thread(self._terminate_process, proc)
            # to_thread cannot be cancelled; terminating the child is what lets
            # the drain threads finish and the task complete.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await run_task
            elapsed = time.monotonic() - started_at
            logger.error("✗ %s — timed out after %.1fs", label, elapsed)
            raise RuntimeError(
                f"{label} timed out after {timeout:.0f}s and was terminated. "
                "Raise SUBPROCESS_TIMEOUT_SECONDS if this workload legitimately runs longer."
            ) from None
        except asyncio.CancelledError:
            proc = process_holder.get("process")
            if proc is not None:
                await asyncio.to_thread(self._terminate_process, proc)
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run_task
            raise

        with callback_lock:
            pending_callbacks = list(callback_futures)
            callback_futures.clear()
        if pending_callbacks:
            await asyncio.gather(*(asyncio.wrap_future(future) for future in pending_callbacks))

        if callback_errors["count"] > _MAX_LOGGED_CALLBACK_ERRORS:
            logger.warning(
                "%s — %d further output-callback errors suppressed.",
                label,
                callback_errors["count"] - _MAX_LOGGED_CALLBACK_ERRORS,
            )
        stdout = "".join(stdout_chunks).strip()
        stderr = "".join(stderr_chunks).strip()
        elapsed = time.monotonic() - started_at
        if exit_code == 0:
            logger.info("✓ %s — done in %.1fs", label, elapsed)
            return CommandResult(stdout=stdout, stderr=stderr)

        logger.error("✗ %s — failed after %.1fs (exit code %d)", label, elapsed, exit_code)
        detail = redact_secrets(stderr or stdout, every) or "No command output."
        raise RuntimeError(f"{label} failed with exit code {exit_code}.\n{detail}")

    @staticmethod
    def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
        """End the child and everything it spawned.

        ``proc.terminate()`` / ``proc.kill()`` alone only ever signal the one
        PID ``Popen`` tracks. WhisperX and the scorer scripts routinely shell
        out to ffmpeg or a helper of their own; on a timeout or a cancelled
        run those grandchildren kept running with no parent, still holding
        the GPU/CPU and the output files the killed run was writing — a
        second run then raced a "zombie" ffmpeg for the same resources. The
        two platform helpers below reach the whole tree instead of just the
        one PID.
        """
        if proc.poll() is not None:
            return
        if os.name == "nt":
            CommandRunner._terminate_process_tree_windows(proc)
        else:
            CommandRunner._terminate_process_group_posix(proc)

    @staticmethod
    def _terminate_process_group_posix(proc: subprocess.Popen[bytes]) -> None:
        # Safe because `run_blocking` always starts POSIX children with
        # `start_new_session=True`, making the child its own process-group
        # leader (pgid == pid) — signalling that group reaches every
        # descendant without needing to walk /proc for them.
        try:
            pgid = os.getpgid(proc.pid)
        except ProcessLookupError:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            pass
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(pgid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)

    @staticmethod
    def _terminate_process_tree_windows(proc: subprocess.Popen[bytes]) -> None:
        # Windows has no signal-based process-group kill that reaches
        # grandchildren; `taskkill /T` walks the OS's own parent-PID records
        # to terminate the whole tree, which is what a bare
        # `proc.terminate()` (TerminateProcess on just this PID) cannot do.
        with contextlib.suppress(Exception):
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=15,
            )
        try:
            proc.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            pass
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
