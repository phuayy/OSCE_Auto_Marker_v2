"""Ending an export record ends only the record of the job that is ending.

Once a job is cancelled or failed for good, its session is unoccupied, so a
newer export can write its own ``clipExport`` record before the old job's
``abandon`` / ``on_final_failure`` runs. That record is attached to the newer
job and must be left running.
"""

from __future__ import annotations

import asyncio

from tests.test_self_reported_job_failures import (  # noqa: F401
    _export_harness,
    _failure_notices,
    _no_backoff,
    _settle,
)


def test_cancelling_an_old_export_job_leaves_a_newer_export_record_alone(tmp_path) -> None:
    async def scenario():
        jobs, clips, sessions, _media, notifications = _export_harness(tmp_path)
        await jobs.repository.initialize()
        old = {
            "id": "job-old", "sessionId": "sess-1", "taskType": "export_clips", "status": "queued",
            "attempts": 0, "maxAttempts": 3, "createdAt": "2026-01-01T00:00:00.000000Z",
            "queuedAt": "2026-01-01T00:00:00.000000Z", "startedAt": None, "endedAt": None,
            "error": None, "payload": {},
        }
        await jobs.repository.write(old)
        sessions.current["clipExport"] = {
            "planId": "plan-new", "status": "running", "jobId": "job-new", "completed": 0, "total": 2,
        }
        await jobs.cancel("job-old", "Job cancelled by API request.")
        assert sessions.current["clipExport"]["status"] == "running"
        assert sessions.current["clipExport"]["jobId"] == "job-new"

    asyncio.run(scenario())


def test_a_final_failure_of_an_old_export_job_leaves_a_newer_export_record_alone(tmp_path) -> None:
    async def scenario():
        jobs, clips, sessions, media, notifications = _export_harness(tmp_path, fail_times=999)
        await jobs.repository.initialize()
        original = media.crop_video_segment

        async def crop(**kw):
            # A newer export's record is what the session holds by the time
            # the old job is failed for good.
            sessions.current["clipExport"] = {
                "planId": "plan-new", "status": "running", "jobId": "job-new", "completed": 0, "total": 2,
            }
            return await original(**kw)

        media.crop_video_segment = crop
        await clips.request_clip_export("sess-1", [200.0, 400.0], [], None)
        job_id = str(sessions.current["clipExport"]["jobId"])
        row = await _settle(jobs, job_id)
        assert row["status"] == "failed"
        assert sessions.current["clipExport"]["status"] == "running"
        assert _failure_notices(notifications) == []

    asyncio.run(scenario())
