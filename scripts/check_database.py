"""Check that the configured database is reachable and ready for this code.

Never migrates, whatever DB_AUTO_MIGRATE says, and never creates a SQLite file.
It does connect the way the app does, which switches a SQLite file to WAL.

Exit codes (the ones deploy_check.py uses): 0 ok; 2 the database is missing or
unreachable; 4 it answers, but its schema is not what this code expects.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT_DIR / "fastapi_backend"
sys.path.insert(0, str(BACKEND_DIR))

from app.core.asyncio_compat import configure_windows_selector_event_loop_policy  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.database.change_tracking import verify_change_tracking  # noqa: E402
from app.database.db_url import DatabaseUrlError, redact_database_url  # noqa: E402 -- redact_ is re-exported for scripts/deploy_check.py
from app.database.orm import OrmDatabase  # noqa: E402

from sqlalchemy.exc import SQLAlchemyError  # noqa: E402


configure_windows_selector_event_loop_policy()


async def main() -> int:
    try:
        source = settings.resolved_database_source
        orm_database = OrmDatabase(source)
    except DatabaseUrlError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    backend = "postgres" if orm_database.url.startswith("postgresql") else "sqlite"

    source_label = str(source) if backend == "sqlite" else redact_database_url(str(source))
    print(f"Database backend: {backend}")
    print(f"Database source: {source_label}")

    # Connecting would create the file, and a mistyped path would pass.
    if backend == "sqlite" and not Path(orm_database.engine.url.database or "").is_file():
        print("Error: this SQLite database does not exist. The app creates it on its first start.", file=sys.stderr)
        return 2
    try:
        await orm_database.initialize(migrate=False)
        await verify_change_tracking(orm_database.engine)
    except SQLAlchemyError as exc:
        print(f"Error: database unreachable: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 4
    finally:
        await orm_database.shutdown()

    print("Database schema: ok")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
