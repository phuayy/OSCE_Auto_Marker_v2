import asyncio

from app.core.config import Settings
from app.database.orm import OrmDatabase
from app.domain.run_estimates import StepHistory, typical_step_durations
from app.repositories.session_repository import SessionRepository
from app.services.session_service import SessionService


def _step(status: str, runtime: float) -> dict:
    return {"status": status, "runtimeSeconds": runtime, "startedAt": "2026-01-01T00:00:00Z"}


def test_medians_per_step_and_per_minute_for_duration_scaled_steps():
    history = [
        StepHistory({"transcription": _step("completed", 60), "content_scoring": _step("completed", 100)}, 600),
        StepHistory({"transcription": _step("completed", 120), "content_scoring": _step("completed", 300)}, 600),
        StepHistory({"whisperx": _step("completed", 240), "content_scoring": _step("completed", 200)}, 1200),
    ]
    typical = typical_step_durations(history)
    assert typical["transcription"] == {"seconds": 120, "secondsPerMinute": 12.0, "samples": 3}
    # A scorer is not scaled by the recording's length.
    assert typical["content_scoring"] == {"seconds": 200, "secondsPerMinute": None, "samples": 3}


def test_failed_running_and_malformed_steps_say_nothing():
    history = [
        StepHistory({"transcription": _step("failed", 999)}, 600),
        StepHistory({"transcription": _step("running", 999)}, 600),
        StepHistory({"transcription": {"status": "completed", "runtimeSeconds": "nan"}}, 600),
        StepHistory({"transcription": {"status": "completed", "runtimeSeconds": -4}}, 600),
        StepHistory({"not_a_step": _step("completed", 5), "llm_preprocess": "junk"}, 600),
        StepHistory(None, None),
    ]
    assert typical_step_durations(history) == {}


def test_a_skipped_step_counts_as_the_nothing_it_took_and_no_length_means_no_rate():
    typical = typical_step_durations([StepHistory({"llm_preprocess": _step("skipped", 0), "transcription": _step("completed", 30)}, None)])
    assert typical["llm_preprocess"]["seconds"] == 0
    assert typical["transcription"]["secondsPerMinute"] is None


def test_service_answers_history_in_flight_oldest_first_and_slots(tmp_path):
    async def run():
        database = OrmDatabase(tmp_path / "estimates.sqlite3")
        repo = SessionRepository(database)
        settings = Settings(root_dir=tmp_path, backend_root=tmp_path)
        service = SessionService(settings, repo)
        await repo.write({
            "id": "done", "name": "done", "status": "completed", "createdAt": "2026-01-01T00:00:00Z",
            "pipeline": {"steps": {"transcription": _step("completed", 90)}},
            "files": {"video": {"media": {"durationSeconds": 540}}},
        })
        await repo.write({"id": "q1", "name": "q1", "status": "queued", "createdAt": "2026-01-02T00:00:00Z"})
        await repo.write({
            "id": "p1", "name": "p1", "status": "processing", "createdAt": "2026-01-01T12:00:00Z",
            "pipeline": {"steps": {"transcription": {"status": "running", "progress": 40, "startedAt": "2026-01-03T00:00:00Z"}}},
        })
        await repo.write({"id": "child", "name": "child", "status": "queued", "parentSessionId": "done", "createdAt": "2026-01-03T00:00:00Z"})
        answer = await service.run_estimates()
        assert answer["typical"]["transcription"] == {"seconds": 90, "secondsPerMinute": 10.0, "samples": 1}
        assert [row["id"] for row in answer["inFlight"]] == ["p1", "q1", "child"]
        assert answer["inFlight"][0]["steps"]["transcription"]["startedAt"] == "2026-01-03T00:00:00Z"
        assert answer["workerSlots"] == max(1, settings.job_worker_concurrency)
        assert answer["gpuSlots"] == settings.gpu_slots
        await database.shutdown()

    asyncio.run(run())
