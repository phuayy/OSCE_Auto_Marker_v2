"""A transcript clean-up cut short by a restart is finished before scoring.

The transcript is recorded before the optional clean-up runs, so a retry takes
the cached-transcript path. That path never looked at the clean-up step: it
stayed ``running`` for ever and the scorers read the uncorrected transcript.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import Settings
from app.core.resources import ResourceLease
from app.pipeline.media import MediaPipeline
from app.pipeline.transcription import registry
from app.services import pipeline_service
from app.services.pipeline_service import PipelineService
from app.services.transcription_router import TranscriptionRouter
from tests.test_pipeline_engine_selection import ScriptedRunner, StubAppSettings
from tests.test_pipeline_service import FakeEvents, FakeSessions
from tests.test_transcription_diarization import stub_script_root

# Made twice, this correction adds a second pair of quotes: "morning." is still in it.
CLEANED = 'Good "morning."'


class SubtitlingRunner(ScriptedRunner):
    """WhisperX writes its SRT and VTT beside the JSON."""

    async def run(self, command: str, args: list[str], label: str, **kwargs: Any) -> Any:
        result = await super().run(command, args, label, **kwargs)
        if command == self.settings.whisperx_bin:
            folder, stem = Path(args[args.index("--output_dir") + 1]), Path(args[0]).stem
            (folder / f"{stem}.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nGood morning.\n", encoding="utf-8")
            (folder / f"{stem}.vtt").write_text("WEBVTT\n\n00:00.000 --> 00:01.000\nGood morning.\n", encoding="utf-8")
        return result


class Preferences(StubAppSettings):
    enabled = True

    async def llm_preprocess_enabled(self, user_id: str | None = None) -> bool:
        return self.enabled


class Preprocessor:
    def __init__(self, *outcomes: Exception | type[BaseException] | None) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    async def run(self, _session: dict[str, Any], _path: Path) -> dict[str, Any]:
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else None
        if outcome is not None:
            raise outcome
        return {"model": "m", "segments": [{"id": 1, "text": CLEANED}]}


class KilledAtWrite(FakeSessions):
    """The process dies just before its ``kill_at``-th session write."""

    kill_at: int | None = None

    async def write(self, session: dict[str, Any]) -> None:
        if self.kill_at is not None and len(self.writes) == self.kill_at:
            self.kill_at = None
            raise asyncio.CancelledError()
        await super().write(session)


class Harness:
    def __init__(self, tmp_path: Path, preprocessor: Preprocessor) -> None:
        settings = Settings(
            root_dir=stub_script_root(tmp_path), backend_root=tmp_path, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
            scorer_python_bin="python", whisperx_device="cpu", enable_scoring=False,
            enable_audio_professionalism=False, enable_communication_scoring=False,
        )
        settings.paths.ensure_layout()
        runner, events = SubtitlingRunner(settings), FakeEvents()
        auth = SimpleNamespace(runtime=SimpleNamespace(whisperx_hf_token="x"))
        media = MediaPipeline(settings, runner, events, auth, gpu=ResourceLease.unbounded())
        self.preferences = Preferences("whisperx")
        self.preprocessor = preprocessor
        video = tmp_path / "video.mp4"
        video.write_bytes(b"x")
        self.sessions = KilledAtWrite(
            {
                "id": "s1", "name": "S", "status": "uploaded", "workflow": "standard",
                "files": {"video": {"absolutePath": str(video)}, "caseStudy": None}, "outputs": {}, "pipeline": {},
            }
        )
        self.service = PipelineService(
            sessions=self.sessions, events=events, media=media, scoring=object(), preprocessor=preprocessor,
            preferences=self.preferences,
            transcription=TranscriptionRouter(
                settings, events, registry.EngineDependencies(settings, runner, events, auth, media),
                preferences=self.preferences,
            ),
        )
        self.scored_texts: list[str] = []
        score = self.service._run_cached_scoring_branches

        async def scoring(session: dict[str, Any]) -> dict[str, Any]:
            self.scored_texts.append(self.transcript()["segments"][0]["text"])
            return await score(session)

        self.service._run_cached_scoring_branches = scoring  # type: ignore[method-assign]

    def run(self) -> None:
        asyncio.run(self.service.process_session_by_id("s1", allow_processing=True))

    def run_killed(self) -> None:
        with pytest.raises(asyncio.CancelledError):
            self.run()

    def transcript(self) -> dict[str, Any]:
        path = self.sessions.current["outputs"]["transcript"]["absolutePath"]
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def subtitles(self) -> list[str]:
        """The last cue of the SRT and of the VTT."""
        outputs = self.sessions.current["outputs"]
        return [
            Path(outputs[key]["absolutePath"]).read_text(encoding="utf-8").splitlines()[-1]
            for key in ("subtitle", "subtitleTrack")
        ]

    def step(self) -> dict[str, Any] | None:
        return self.sessions.current["pipeline"]["steps"].get("llm_preprocess")

    def running(self) -> list[str]:
        steps = self.sessions.current["pipeline"]["steps"]
        return [name for name, state in steps.items() if state["status"] == "running"]


def test_an_interrupted_clean_up_runs_again_before_scoring(tmp_path: Path) -> None:
    harness = Harness(tmp_path, Preprocessor(asyncio.CancelledError))
    harness.run_killed()
    harness.run()

    assert harness.preprocessor.calls == 2
    assert harness.scored_texts == [CLEANED]
    assert harness.step()["status"] == "completed"
    assert harness.sessions.current["pipeline"]["currentStep"] is None


def test_a_kill_at_any_session_write_still_scores_the_cleaned_transcript(tmp_path: Path) -> None:
    clean = Harness(tmp_path / "clean", Preprocessor())
    clean.run()
    writes = len(clean.sessions.writes)
    assert writes > 8

    for kill_at in range(writes):
        harness = Harness(tmp_path / f"kill-{kill_at}", Preprocessor())
        harness.sessions.kill_at = kill_at
        harness.run_killed()
        harness.run()

        assert harness.scored_texts[-1] == CLEANED, kill_at
        assert harness.step()["status"] == "completed", kill_at
        assert harness.step()["metadata"] == {"changedSegments": 1, "rejectedSegments": 0}, kill_at
        assert harness.running() == [], kill_at
        assert harness.subtitles() == [CLEANED, CLEANED], kill_at
        assert harness.sessions.current["status"] == "completed", kill_at
        assert len(harness.transcript()["llmPreprocess"]["changes"]) == 1, kill_at


def test_a_kill_between_the_two_subtitle_files_patches_each_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = Harness(tmp_path, Preprocessor())
    patch = pipeline_service.apply_replacements_to_file

    def killed_at_the_vtt(path: Path, replacements: list[dict[str, Any]]) -> bool:
        if path.suffix == ".vtt":
            raise asyncio.CancelledError()
        return patch(path, replacements)

    monkeypatch.setattr(pipeline_service, "apply_replacements_to_file", killed_at_the_vtt)
    harness.run_killed()
    monkeypatch.setattr(pipeline_service, "apply_replacements_to_file", patch)
    harness.run()

    assert harness.subtitles() == [CLEANED, CLEANED]
    assert harness.step()["status"] == "completed"


def test_a_clean_up_already_in_the_transcript_is_not_paid_for_twice(tmp_path: Path) -> None:
    harness = Harness(tmp_path, Preprocessor())
    harness.run()
    # Killed after the transcript was rewritten, before the step said so.
    harness.sessions.current["pipeline"]["steps"]["llm_preprocess"] = {"status": "running"}
    harness.preferences.enabled = False
    harness.run()

    assert harness.preprocessor.calls == 1
    assert harness.step()["status"] == "completed"
    assert harness.step()["metadata"]["changedSegments"] == 1


def test_a_clean_up_switched_off_since_is_skipped(tmp_path: Path) -> None:
    harness = Harness(tmp_path, Preprocessor(asyncio.CancelledError))
    harness.run_killed()
    harness.preferences.enabled = False
    harness.run()

    assert harness.preprocessor.calls == 1
    assert harness.step()["status"] == "skipped"
    assert harness.scored_texts == ["Good morning."]


@pytest.mark.parametrize("enabled_first", [True, False])
def test_a_rescore_reuses_the_transcript_as_the_first_run_left_it(tmp_path: Path, enabled_first: bool) -> None:
    harness = Harness(tmp_path, Preprocessor())
    harness.preferences.enabled = enabled_first
    harness.run()
    harness.preferences.enabled = True
    settled, transcript = harness.step(), harness.transcript()
    harness.run()

    assert harness.preprocessor.calls == int(enabled_first)
    assert harness.step() == settled
    assert harness.transcript() == transcript


def test_a_failed_clean_up_stays_failed(tmp_path: Path) -> None:
    harness = Harness(tmp_path, Preprocessor(RuntimeError("model exploded")))
    harness.run()
    harness.run()

    assert harness.preprocessor.calls == 1
    assert harness.step()["status"] == "failed"


def test_a_session_from_before_the_step_existed_is_left_alone(tmp_path: Path) -> None:
    harness = Harness(tmp_path, Preprocessor())
    harness.preferences.enabled = False
    harness.run()
    harness.preferences.enabled = True
    del harness.sessions.current["pipeline"]["steps"]["llm_preprocess"]
    harness.run()

    assert harness.preprocessor.calls == 0
    assert harness.step() is None


def test_a_transcript_already_marked_is_not_rewritten_under_the_marks(tmp_path: Path) -> None:
    """A session the old build scored past its interrupted clean-up: re-scoring
    one branch must not leave the other branch's marks about another text."""
    harness = Harness(tmp_path, Preprocessor(asyncio.CancelledError))
    harness.run_killed()
    harness.sessions.current["outputs"]["communicationScores"] = {"absolutePath": str(tmp_path / "kept.json")}
    harness.service._run_cached_scoring_branches = _no_scoring  # type: ignore[method-assign]
    harness.run()

    assert harness.preprocessor.calls == 1
    assert harness.transcript()["segments"][0]["text"] == "Good morning."
    assert harness.step()["status"] == "failed"
    assert "Re-run" in harness.step()["error"]


async def _no_scoring(_session: dict[str, Any]) -> dict[str, Any]:
    return {}
