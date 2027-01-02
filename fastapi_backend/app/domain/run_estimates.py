"""How long each pipeline step usually takes here, learnt from finished runs.

The session cards estimate when an in-flight run will finish. A step's live
percentage says how far *that step* is, but nothing about the steps still to
come, and those differ by orders of magnitude (normalising a transcript takes
a second, transcribing it minutes). So the estimate needs each step's usual
length on *this* deployment's hardware, which only its own history can say.

Pure: the repository hands over the recent finished sessions' ``pipeline.steps``
documents and their recording lengths, and this answers medians. The browser
(``src/lib/runEstimate.js``) turns them into a countdown.
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median
from typing import Any, Iterable

from app.domain.enums import PipelineStep, StepStatus

# A step whose length follows the recording's (decoding and detecting run over
# every second of it) is also summarised per minute of recording, so a three
# hour recording is not estimated like a ten minute one. The scorers read a
# transcript, and their length follows it far more loosely: a plain median.
DURATION_SCALED_STEPS: frozenset[str] = frozenset(
    {
        PipelineStep.AUDIO_EXTRACTION,
        PipelineStep.TRANSCRIPTION,
        PipelineStep.PERSON_DETECTION,
        PipelineStep.BELL_DETECTION,
        PipelineStep.STITCHING,
    }
)

# Finished sessions read for the medians: enough to smooth one odd run, few
# enough that the estimate follows a hardware or model change within a day.
HISTORY_LIMIT = 60

# A recording shorter than this says nothing reliable per minute.
_MIN_SCALED_SECONDS = 30.0

_LEGACY_ALIASES = {PipelineStep.WHISPERX.value: PipelineStep.TRANSCRIPTION.value}
_KNOWN_STEPS = {step.value for step in PipelineStep} - {PipelineStep.WHISPERX.value}
_FINISHED = {StepStatus.COMPLETED.value, StepStatus.SKIPPED.value}


@dataclass(frozen=True)
class StepHistory:
    """One finished session as the estimate reads it."""

    steps: Any
    duration_seconds: float | None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number < 0 or number == float("inf"):
        return None
    return number


def typical_step_durations(history: Iterable[StepHistory]) -> dict[str, dict[str, Any]]:
    """``{step: {seconds, secondsPerMinute, samples}}`` over finished steps.

    ``seconds`` is the median runtime; ``secondsPerMinute`` the median runtime
    per minute of recording, for a duration-scaled step whose sessions knew
    their length (else ``None``). A skipped step counts as the near-zero time
    it took, so a step a deployment has switched off is estimated as nothing.
    A step that never finished here is absent.
    """
    runtimes: dict[str, list[float]] = {}
    per_minute: dict[str, list[float]] = {}
    for entry in history:
        if not isinstance(entry.steps, dict):
            continue
        duration = _number(entry.duration_seconds)
        for raw_name, state in entry.steps.items():
            if not isinstance(state, dict):
                continue
            name = _LEGACY_ALIASES.get(str(raw_name), str(raw_name))
            if name not in _KNOWN_STEPS or str(state.get("status") or "").lower() not in _FINISHED:
                continue
            runtime = _number(state.get("runtimeSeconds"))
            if runtime is None:
                continue
            runtimes.setdefault(name, []).append(runtime)
            if name in DURATION_SCALED_STEPS and duration is not None and duration >= _MIN_SCALED_SECONDS:
                per_minute.setdefault(name, []).append(runtime / (duration / 60.0))
    return {
        name: {
            "seconds": round(median(values), 2),
            "secondsPerMinute": round(median(per_minute[name]), 3) if per_minute.get(name) else None,
            "samples": len(values),
        }
        for name, values in sorted(runtimes.items())
    }
