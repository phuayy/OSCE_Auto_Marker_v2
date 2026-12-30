"""Transcript post-processing must not freeze the event loop.

Corpus correction is pure CPU (difflib + Double Metaphone per window per term):
tens of seconds for a realistic corpus. Run inline in the pipeline's coroutine
it stalls every HTTP request, the change feed and the job heartbeats of the
process. These tests pin three things: the optimised matcher still produces
byte-identical output (golden captured from the pre-optimisation code), the
loop keeps ticking while a large corpus is corrected, and the edge cases of the
step keep their behaviour across the thread hop.
"""
from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

from app.pipeline import transcript_correction
from app.pipeline.transcript_correction import CorrectionPolicy, correct_segments
from app.services import pipeline_service
from app.services.pipeline_service import PipelineService

from tests.golden_correction_fixture import build_fixture
from tests.test_pipeline_service import FakeEvents, FakeMedia, build_settings

GOLDEN = Path(__file__).parent / "data" / "transcript_correction_golden.json"
LOOP_ANSWER_TIMEOUT_SECONDS = 5.0


def build_service(tmp_path: Path) -> PipelineService:
    return PipelineService(
        sessions=None, events=FakeEvents(), media=FakeMedia(build_settings(tmp_path)), scoring=None
    )


def loop_answers_during(work: Callable[[Callable[[], None]], Coroutine[Any, Any, None]]) -> bool:
    """Run ``work(checkpoint)`` and tell whether the loop answered at the checkpoint.

    The step under test calls ``checkpoint`` from inside its CPU work, and it waits
    there for the loop. A loop the step is blocking never answers, however fast the
    machine; one that is only slow, on a busy machine, answers late.
    """
    answers: list[bool] = []

    async def main() -> None:
        loop = asyncio.get_running_loop()

        def checkpoint() -> None:
            answered = threading.Event()
            loop.call_soon_threadsafe(answered.set)
            answers.append(answered.wait(timeout=LOOP_ANSWER_TIMEOUT_SECONDS))

        await work(checkpoint)

    asyncio.run(main())
    assert answers, "the step never reached its CPU work"
    return all(answers)


def test_correction_output_is_identical_to_the_golden_capture() -> None:
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    segments, terms = build_fixture(40, 40)

    corrections = correct_segments(segments, terms, CorrectionPolicy())

    assert corrections == golden["corrections"]
    assert [segment["text"] for segment in segments] == golden["texts"]


def test_segments_without_text_and_unicode_are_handled() -> None:
    segments = [{"id": 1, "text": None}, {"id": 2}, {"id": 3, "text": "  "}, {"id": 4, "text": "Café, the nasal blog naïve."}]
    corrections = correct_segments(segments, ["nasal block", "paracetamol"])

    assert segments[3]["text"] == "Café, the nasal block naïve."
    assert [c["segmentId"] for c in corrections] == [4]
    assert correct_segments([], ["paracetamol"]) == []


def test_loop_stays_responsive_while_a_large_corpus_is_corrected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = build_service(tmp_path)
    segments, terms = build_fixture(60, 40)
    real = transcript_correction.correct_segments
    session = {"id": "s1", "corpus": {"name": "big", "terms": terms}}
    transcript = {"segments": segments}

    async def correct(checkpoint: Callable[[], None]) -> None:
        def observed(*args: Any, **kwargs: Any) -> Any:
            checkpoint()
            return real(*args, **kwargs)

        monkeypatch.setattr(pipeline_service, "correct_segments", observed)
        await service._apply_corpus_corrections(session, transcript, {})

    assert loop_answers_during(correct), "the correction ran on the event loop"
    assert transcript["corrections"], "fixture should exercise real corrections"


def test_loop_stays_responsive_while_screening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = build_service(tmp_path)

    transcript = {"segments": [{"id": 1, "text": "hello there"}]}

    async def screen(checkpoint: Callable[[], None]) -> None:
        def observed(segments: list[dict[str, Any]], **_: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            checkpoint()
            return segments, []

        monkeypatch.setattr(pipeline_service, "screen_segments", observed)
        await service._screen_hallucinations({"id": "s1"}, transcript)

    assert loop_answers_during(screen), "the screening ran on the event loop"
    assert transcript["hallucinations"] == []


def test_empty_corpus_returns_early_without_a_thread_hop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = build_service(tmp_path)
    hops: list[Any] = []

    async def spy(func: Any, *args: Any, **kwargs: Any) -> Any:
        hops.append(func)
        return func(*args, **kwargs)

    monkeypatch.setattr(pipeline_service.asyncio, "to_thread", spy)
    transcript = {"segments": [{"id": 1, "text": "nasal blog"}]}

    asyncio.run(service._apply_corpus_corrections({"id": "s1", "corpus": {"name": "c", "terms": []}}, transcript, {}))

    assert hops == []
    assert transcript["corrections"] == []
    assert transcript["segments"][0]["text"] == "nasal blog"


def test_transcript_with_no_segments_is_a_no_op(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    transcript: dict[str, Any] = {"segments": []}

    asyncio.run(service._apply_corpus_corrections({"id": "s1", "corpus": {"name": "c", "terms": ["paracetamol"]}}, transcript, {}))
    asyncio.run(service._screen_hallucinations({"id": "s1"}, transcript))

    assert transcript["corrections"] == []
    assert transcript["hallucinations"] == []


def test_screening_disabled_by_settings_skips_the_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = PipelineService(
        sessions=None,
        events=FakeEvents(),
        media=FakeMedia(build_settings(tmp_path, transcript_hallucination_filter=False)),
        scoring=None,
    )

    def boom(*_: Any, **__: Any) -> Any:
        raise AssertionError("screening must not run when disabled")

    monkeypatch.setattr(pipeline_service, "screen_segments", boom)
    transcript = {"segments": [{"id": 1, "text": "hello"}]}

    asyncio.run(service._screen_hallucinations({"id": "s1"}, transcript))

    assert transcript["hallucinations"] == []


def test_exception_in_the_threaded_correction_is_recorded_the_same_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = build_service(tmp_path)

    def explode(*_: Any, **__: Any) -> Any:
        raise RuntimeError("matcher blew up")

    monkeypatch.setattr(pipeline_service, "correct_segments", explode)
    transcript = {"segments": [{"id": 1, "text": "nasal blog"}]}

    asyncio.run(service._apply_corpus_corrections({"id": "s1", "corpus": {"name": "c", "terms": ["nasal block"]}}, transcript, {}))

    assert transcript["corrections"] == []
    assert transcript["segments"][0]["text"] == "nasal blog"


def test_threaded_correction_still_patches_subtitle_files(tmp_path: Path) -> None:
    service = build_service(tmp_path)
    srt = tmp_path / "a.srt"
    srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nI have a nasal blog\n", encoding="utf-8")
    transcript = {"segments": [{"id": 1, "text": "I have a nasal blog"}]}

    asyncio.run(
        service._apply_corpus_corrections(
            {"id": "s1", "corpus": {"name": "c", "terms": ["nasal block"]}}, transcript, {"srtAbsolutePath": str(srt)}
        )
    )

    assert transcript["segments"][0]["text"] == "I have a nasal block"
    assert "nasal block" in srt.read_text(encoding="utf-8")


def test_module_exports_are_the_ones_the_pipeline_patches() -> None:
    assert pipeline_service.correct_segments is transcript_correction.correct_segments
