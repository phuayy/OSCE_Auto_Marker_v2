"""scripts/check_database.py asks about the database; it must not change it."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from alembic import command

from app.database.migration_runner import _build_config

ROOT_DIR = Path(__file__).resolve().parents[2]


def _check(url: str, tmp_path: Path, **extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT_DIR / "scripts" / "check_database.py")],
        cwd=ROOT_DIR,
        env={**os.environ, "APP_DATABASE_URL": url, "DATABASE_URL": "", "STORAGE_ROOT": str(tmp_path / "storage"), **extra},
        capture_output=True,
        text=True,
        timeout=60,
    )


def _database(tmp_path: Path, revision: str) -> tuple[Path, str]:
    path = tmp_path / "app.sqlite3"
    url = f"sqlite:///{path.as_posix()}"
    command.upgrade(_build_config(url), revision)
    return path, url


def _execute(path: Path, sql: str) -> list:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(sql).fetchall()
        connection.commit()
        return rows
    finally:
        connection.close()


def test_a_current_database_passes(tmp_path: Path) -> None:
    _, url = _database(tmp_path, "head")

    result = _check(url, tmp_path)

    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


@pytest.mark.parametrize("auto_migrate", ["true", "false"])
def test_a_schema_behind_head_is_reported_and_not_migrated(tmp_path: Path, auto_migrate: str) -> None:
    path, url = _database(tmp_path, "0015")

    result = _check(url, tmp_path, DB_AUTO_MIGRATE=auto_migrate)

    assert result.returncode == 4
    assert "alembic upgrade head" in result.stderr
    assert _execute(path, "SELECT version_num FROM alembic_version") == [("0015",)]


def test_a_missing_change_tracking_trigger_is_reported(tmp_path: Path) -> None:
    path, url = _database(tmp_path, "head")
    _execute(path, "DROP TRIGGER trg_users_change_update")

    result = _check(url, tmp_path)

    assert result.returncode == 4
    assert "trg_users_change_update" in result.stderr


def test_a_mistyped_sqlite_path_is_refused_and_not_created(tmp_path: Path) -> None:
    missing = tmp_path / "typo.sqlite3"

    result = _check(f"sqlite:///{missing.as_posix()}", tmp_path)

    assert result.returncode == 2
    assert "does not exist" in result.stderr
    assert not missing.exists()


def test_an_unreachable_server_is_an_error_without_a_traceback(tmp_path: Path) -> None:
    result = _check("postgresql+psycopg://user:s3cr3t@127.0.0.1:1/db?connect_timeout=2", tmp_path)

    assert result.returncode == 2
    assert "Traceback" not in result.stderr and "s3cr3t" not in result.stdout + result.stderr
