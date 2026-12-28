"""The real API and the built page, on an empty throwaway deployment.

Usage: python e2e/serve.py <empty directory> <port>   (after `npm run build`)

Everything lives in that directory: the database, the uploads, the secrets. One
finished session is stored first, so the results view has marks to show without
a model. Queued jobs are never started: nothing here transcribes or scores.
"""
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
work, port = Path(sys.argv[1]).resolve(), sys.argv[2]
# Set, never left to a developer's .env: an unset or empty value is read from it.
os.environ.update(
    APP_DATABASE_URL=f"sqlite:///{(work / 'e2e.sqlite3').as_posix()}",
    STORAGE_ROOT=str(work / "storage"),
    STORAGE_BACKEND="local",
    OBJECT_STORAGE_ROOT=str(work / "storage" / "objects"),
    OBJECT_STORAGE_STAGING_ROOT=str(work / "storage" / "staging"),
    API_HOST="127.0.0.1",
    API_PORT=port,
    APP_PUBLIC_URL=f"http://127.0.0.1:{port}",
    ENVIRONMENT="development",
    AUTH_SECRET="e2e-only-secret-that-signs-nothing-real",
    DEFAULT_ADMIN_USERNAME="admin",
    DEFAULT_ADMIN_PASSWORD="e2e-first-password",
    EMAIL_BACKEND="console",
    INVITE_LINK_VISIBLE_TO_ADMIN="true",
    JOB_QUEUE_BACKEND="local",
    LOCAL_JOB_AUTO_START="false",
    TRANSCRIPTION_PREFETCH_MODELS="false",
    GOOGLE_DRIVE_IMPORT_ENABLED="false",
    SERVE_FRONTEND="true",
    FRONTEND_DIST_DIR=str(ROOT / "dist"),
)
sys.path[:0] = [str(ROOT / "fastapi_backend"), str(ROOT / "scripts")]

from app.core.artifacts import artifact_metadata  # noqa: E402
from app.core.utils import utc_now_iso  # noqa: E402
from app.domain.sessions import SessionStatus, empty_outputs  # noqa: E402
from app.services.container import create_container  # noqa: E402

SESSION_ID = "e2e-finished-session"
CRITERIA = [("Introduces themselves", "Yes"), ("Asks about allergies", "Yes"), ("Explains the treatment", "No")]


async def seed() -> None:
    container = create_container()
    await container.artifacts.ensure_storage_layout()
    await container.orm_database.initialize()
    paths = container.settings.paths

    def store(directory: Path, media: str, payload: dict) -> dict:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{SESSION_ID}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return artifact_metadata(path, media)

    outputs = empty_outputs()
    outputs["transcript"] = store(paths.output_transcripts_dir, "/media/transcripts", {
        "schema": "whisperx-segments-v1",
        "segments": [{"id": 0, "start": 0.0, "end": 4.0, "speaker": "SPEAKER_00", "text": "Hello, I am the pharmacist."}],
    })
    outputs["scores"] = store(paths.output_scores_dir, "/media/scores", {
        "criteria": [
            {"label": label, "is_critical": False, "value": value, "reason": f"Reason for {label}", "timestamp": "00:00:01"}
            for label, value in CRITERIA
        ],
        "scoring_summary": {"yes_count": 2, "total_criteria": 3, "pass_fail": "Pass"},
        "keep_start_stop": {"keep": ["Greeting"], "start": ["Explaining"], "stop": ["Rushing"]},
        "overall_summary": "A clear start.",
        "model": "e2e",
    })
    session = {
        "id": SESSION_ID, "name": "Finished station", "createdAt": utc_now_iso(), "status": SessionStatus.COMPLETED,
        "workflow": "standard", "files": {"video": None, "caseStudy": None}, "outputs": outputs,
    }
    await container.sessions.create_named(session)
    await container.assessments.record_session_results(session)
    await container.orm_database.engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed())
    from run_api import serve

    serve("127.0.0.1", int(port))
