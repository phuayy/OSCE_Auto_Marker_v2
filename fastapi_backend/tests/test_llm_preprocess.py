from __future__ import annotations

import copy
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from app.core.json_utils import read_json_file
from app.pipeline.llm_preprocess import diff_replacements, judge_correction, merge_corrected_segments
from app.services.pipeline_service import PipelineService
from tests.fixtures.session_store import SessionUpdateMixin
from tests.fixtures.events import RecordingEvents as _FakeEvents


def build_transcript() -> dict[str, Any]:
    return {
        "schema": "whisperx-segments-v1",
        "segments": [
            {"id": 1, "speaker": "SPEAKER_00", "start": 0.0, "end": 2.0, "text": "I have a block nurse today."},
            {"id": 2, "speaker": "SPEAKER_01", "start": 2.0, "end": 4.0, "text": "Take parasympamol twice daily."},
            {"id": 3, "speaker": "SPEAKER_00", "start": 4.0, "end": 5.0, "text": "Thank you."},
        ],
    }


def test_merge_applies_by_id_and_logs_changes() -> None:
    transcript = build_transcript()
    changes = merge_corrected_segments(
        transcript,
        [
            {"id": 1, "text": "I have a blocked nose today."},
            {"id": 2, "text": "Take paracetamol twice daily."},
            {"id": 3, "text": "Thank you."},
        ],
    )
    assert transcript["segments"][0]["text"] == "I have a blocked nose today."
    assert transcript["segments"][1]["text"] == "Take paracetamol twice daily."
    assert [change["segmentId"] for change in changes] == [1, 2]
    # Timestamps and speakers are untouched by design.
    assert transcript["segments"][0]["start"] == 0.0
    assert transcript["segments"][0]["speaker"] == "SPEAKER_00"


def test_merge_missing_id_falls_back_and_invented_id_is_ignored() -> None:
    transcript = build_transcript()
    changes = merge_corrected_segments(
        transcript,
        [{"id": 2, "text": "Take paracetamol twice daily."}, {"id": 99, "text": "hallucinated"}],
    )
    assert transcript["segments"][0]["text"] == "I have a block nurse today."
    assert len(changes) == 1 and changes[0]["segmentId"] == 2


def test_merge_empty_reply_raises_for_transcript_with_text() -> None:
    with pytest.raises(ValueError):
        merge_corrected_segments(build_transcript(), [])


def test_merge_empty_reply_is_fine_for_empty_transcript() -> None:
    assert merge_corrected_segments({"segments": [{"id": 1, "text": "  "}]}, []) == []


def test_diff_replacements_word_level() -> None:
    replacements = diff_replacements("Take parasympamol twice daily.", "Take paracetamol twice daily.")
    assert replacements == [{"original": "parasympamol", "corrected": "paracetamol"}]
    assert diff_replacements("same text", "same text") == []


class _FakeSessions(SessionUpdateMixin):
    def __init__(self, session: dict[str, Any] | None = None) -> None:
        self.session: dict[str, Any] | None = session
        self.writes = 0

    async def read(self, _session_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.session or {})

    async def write(self, session: dict[str, Any]) -> None:
        self.writes += 1
        self.session = copy.deepcopy(session)


class _FakeAppSettings:
    def __init__(self, enabled: bool) -> None:
        self._enabled = enabled

    async def llm_preprocess_enabled(self, user_id: str | None = None) -> bool:
        return self._enabled


class _FakePreprocessor:
    def __init__(self, payload: dict[str, Any] | None = None, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls = 0

    async def run(self, _session: dict[str, Any], _transcript_path: Path) -> dict[str, Any]:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.payload or {}


def build_service(preprocessor: Any, enabled: bool | None, session: dict[str, Any] | None = None) -> PipelineService:
    preferences = _FakeAppSettings(enabled) if enabled is not None else None
    return PipelineService(
        _FakeSessions(session),
        events=_FakeEvents(),
        media=None,
        scoring=None,
        preprocessor=preprocessor,
        preferences=preferences,
    )


def write_transcript(tmp_path: Path) -> tuple[dict[str, Any], Path]:
    transcript = build_transcript()
    transcript_path = tmp_path / "transcript.json"
    transcript_path.write_text(json.dumps(transcript), encoding="utf-8")
    return transcript, transcript_path


def test_step_completes_rewrites_transcript_and_patches_subtitles(tmp_path: Path) -> None:
    transcript, transcript_path = write_transcript(tmp_path)
    srt_path = tmp_path / "audio.srt"
    srt_path.write_text("1\n00:00:02,000 --> 00:00:04,000\nTake parasympamol twice daily.\n", encoding="utf-8")

    preprocessor = _FakePreprocessor(
        payload={
            "schema": "llm-preprocess-v1",
            "model": "nvidia/nemotron-test",
            "segments": [
                {"id": 1, "text": "I have a blocked nose today."},
                {"id": 2, "text": "Take paracetamol twice daily."},
                {"id": 3, "text": "Thank you."},
            ],
        }
    )
    session = {
        "id": "sess-1",
        "pipeline": {},
        "outputs": {"transcript": {"absolutePath": str(transcript_path), "sizeBytes": 1}},
    }
    service = build_service(preprocessor, enabled=True, session=session)

    asyncio.run(
        service._run_llm_preprocess(session, transcript, {"srtAbsolutePath": str(srt_path)}, transcript_path)
    )

    step = session["pipeline"]["steps"]["llm_preprocess"]
    assert step["status"] == "completed"
    assert step["metadata"]["changedSegments"] == 2
    stored = read_json_file(transcript_path)
    assert stored["segments"][1]["text"] == "Take paracetamol twice daily."
    assert stored["llmPreprocess"]["applied"] is True
    assert len(stored["llmPreprocess"]["changes"]) == 2
    assert "paracetamol" in srt_path.read_text(encoding="utf-8")
    assert session["outputs"]["transcript"]["sizeBytes"] == transcript_path.stat().st_size


def test_step_skipped_when_toggle_off(tmp_path: Path) -> None:
    transcript, transcript_path = write_transcript(tmp_path)
    original_bytes = transcript_path.read_bytes()
    preprocessor = _FakePreprocessor()
    session = {"id": "sess-1", "pipeline": {}, "outputs": {}}
    service = build_service(preprocessor, enabled=False, session=session)

    asyncio.run(service._run_llm_preprocess(session, transcript, {}, transcript_path))

    assert session["pipeline"]["steps"]["llm_preprocess"]["status"] == "skipped"
    assert preprocessor.calls == 0
    assert transcript_path.read_bytes() == original_bytes


def test_step_skipped_when_not_wired() -> None:
    # Constructor defaults (no preprocessor/app_settings) never break the run.
    session = {"id": "sess-1", "pipeline": {}, "outputs": {}}
    service = PipelineService(_FakeSessions(session), events=_FakeEvents(), media=None, scoring=None)

    asyncio.run(service._run_llm_preprocess(session, {"segments": []}, {}, Path("missing.json")))

    assert session["pipeline"]["steps"]["llm_preprocess"]["status"] == "skipped"


def test_step_failure_is_recorded_but_does_not_raise(tmp_path: Path) -> None:
    transcript, transcript_path = write_transcript(tmp_path)
    original_bytes = transcript_path.read_bytes()
    session = {"id": "sess-1", "pipeline": {}, "outputs": {}}
    service = build_service(_FakePreprocessor(error=RuntimeError("model exploded")), enabled=True, session=session)

    asyncio.run(service._run_llm_preprocess(session, transcript, {}, transcript_path))

    step = session["pipeline"]["steps"]["llm_preprocess"]
    assert step["status"] == "failed"
    assert "model exploded" in step["error"]
    # Scoring proceeds with the uncorrected transcript artifact.
    assert transcript_path.read_bytes() == original_bytes


# --- "Obvious ASR errors only" is enforced by the merge, not by the prompt alone.

REFUSAL = "I'm not going to ask about allergies, just take the tablets."
REWRITE = "Before I give you this, do you have any allergies to medicines? Let me wash my hands first."


def test_a_wholesale_rewrite_keeps_what_was_said_and_records_the_rejection() -> None:
    transcript = {"segments": [{"id": 0, "start": 0.0, "end": 4.0, "speaker": "SPEAKER_00", "text": REFUSAL}]}
    rejected: list[dict[str, Any]] = []

    changes = merge_corrected_segments(transcript, [{"id": 0, "text": REWRITE}], rejected=rejected)

    assert transcript["segments"][0]["text"] == REFUSAL
    assert changes == []
    assert rejected == [
        {"segmentId": 0, "original": REFUSAL, "proposed": REWRITE, "reason": "too_different"}
    ]


@pytest.mark.parametrize(
    ("original", "proposed"),
    [
        ("I have a block nurse today.", "I have a blocked nose today."),
        ("Take parasympamol twice daily.", "Take paracetamol twice daily."),
        ("Have you taken any para set a mole for it", "Have you taken any paracetamol for it"),
        ("I have block nose since monday", "I have a blocked nose since Monday."),
        ("um so uh how long have you had the cough", "Um, so, uh, how long have you had the cough?"),
        # A negation spelled out or contracted keeps its polarity.
        ("I can not walk very far", "I cannot walk very far"),
        ("I don't smoke", "I do not smoke"),
        ("The pain isn't there all the time is it", "The pain is not there all the time is it"),
        ("I won't take it", "I will not take it"),
        # A number left as it was does not stop a fix beside it.
        ("I take two para set a mole", "I take two paracetamol"),
        # The same number written another way is not a changed number.
        ("I take 10mg at night", "I take 10 mg at night"),
        ("I take 1,000 milligrams", "I take 1000 milligrams"),
        ("my vitamin B 12 level", "my vitamin B12 level"),
        ("about 0.5 milligrams of para set a mole", "about .5 milligrams of paracetamol"),
    ],
)
def test_an_obvious_asr_correction_is_still_applied(original: str, proposed: str) -> None:
    assert judge_correction(original, proposed) is None
    transcript = {"segments": [{"id": 1, "text": original}]}
    changes = merge_corrected_segments(transcript, [{"id": 1, "text": proposed}])
    assert transcript["segments"][0]["text"] == proposed
    assert len(changes) == 1


LONG = (
    "Okay so I can see you have had this cough for about three weeks now and it gets worse at night, "
    "and you mentioned some chest tightness when you climb the stairs at home"
)


@pytest.mark.parametrize(
    ("original", "proposed", "reason"),
    [
        # A clause appended to a long segment stays above any similarity floor.
        (LONG, LONG + " and do you have any allergies to medicines", "words_added"),
        # ...and so does a clause cut out of one.
        ("I'm not going to ask about allergies, " + LONG, LONG, "words_removed"),
        # A filler replaced by a question is not a respelling.
        ("um " + LONG, "Do you have any allergies? " + LONG, "words_added"),
        # Polarity decides a yes/no criterion; it is never an "obvious" fix.
        ("I did ask about your allergies earlier", "I did not ask about your allergies earlier", "negation_changed"),
        ("I don't smoke at all", "I do smoke at all", "negation_changed"),
        ("yes", "no", "too_different"),
        ("No I smoke", "I don't smoke", "negation_changed"),
        # A dose, a duration or a count is never a respelling, whatever the
        # letters say: one word swapped clears every other floor.
        ("I take fifteen milligrams twice a day", "I take fifty milligrams twice a day", "number_changed"),
        ("I take 15 milligrams twice a day", "I take 50 milligrams twice a day", "number_changed"),
        ("it started about three days ago", "it started about thirty days ago", "number_changed"),
        ("twenty five milligrams", "25 milligrams", "number_changed"),
        # A decimal point is part of the number, not punctuation.
        ("I take 3.5 milligrams", "I take 3-5 milligrams", "number_changed"),
        ("I take 1.5 milligrams", "I take 1 5 milligrams", "number_changed"),
        ("I take .5 milligrams", "I take 5 milligrams", "number_changed"),
        # An informal "no", and "with" turned "without", flip an answer too.
        ("Nope I smoke", "Yep I smoke", "negation_changed"),
        ("Nah I drink most days", "Yeah I drink most days", "negation_changed"),
        ("chest pain with breathing", "chest pain without breathing", "negation_changed"),
    ],
)
def test_a_change_to_what_was_said_is_rejected(original: str, proposed: str, reason: str) -> None:
    assert judge_correction(original, proposed) == reason
    transcript = {"segments": [{"id": 7, "text": original}]}
    rejected: list[dict[str, Any]] = []
    assert merge_corrected_segments(transcript, [{"id": 7, "text": proposed}], rejected=rejected) == []
    assert transcript["segments"][0]["text"] == original
    assert [item["reason"] for item in rejected] == [reason]


def test_the_step_records_rejections_beside_the_changes(tmp_path: Path) -> None:
    transcript, transcript_path = write_transcript(tmp_path)
    preprocessor = _FakePreprocessor(
        payload={
            "schema": "llm-preprocess-v1",
            "model": "nvidia/nemotron-test",
            "segments": [
                {"id": 1, "text": "I have a blocked nose today."},
                {"id": 2, "text": "Have you any allergies? Let me wash my hands first."},
                {"id": 3, "text": "Thank you."},
            ],
        }
    )
    session = {"id": "sess-1", "pipeline": {}, "outputs": {}}
    service = build_service(preprocessor, enabled=True, session=session)

    asyncio.run(service._run_llm_preprocess(session, transcript, {}, transcript_path))

    stored = read_json_file(transcript_path)
    assert stored["segments"][1]["text"] == "Take parasympamol twice daily."
    assert [change["segmentId"] for change in stored["llmPreprocess"]["changes"]] == [1]
    assert [(item["segmentId"], item["reason"]) for item in stored["llmPreprocess"]["rejected"]] == [
        (2, "too_different")
    ]
    metadata = session["pipeline"]["steps"]["llm_preprocess"]["metadata"]
    assert metadata == {"changedSegments": 1, "rejectedSegments": 1}
