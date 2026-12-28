"""scripts/backup_database.py must never destroy the data it exists to protect.

Subprocess-based like test_backup_database.py, whose helpers it shares.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app.database.migration_runner import _build_config
from tests.test_backup_database import _backup_of, _db_path, _env, _insert_marker_row, _migrate, _restore, _run, _session_names


@pytest.mark.parametrize("days", ["0", "-1"])
def test_a_retention_below_one_day_is_refused_before_anything_is_written(tmp_path: Path, days: str) -> None:
    env = _env(tmp_path)
    _migrate(_db_path(env))
    dest = tmp_path / "backups"
    dest.mkdir()
    earlier = dest / "osce-db-20260101T000000Z-0019.sqlite3"
    earlier.write_bytes(b"earlier")

    result = _run(env, "--dest", str(dest), "--prune-days", days)

    assert result.returncode == 2
    assert "at least 1 day" in result.stderr
    assert [path.name for path in dest.iterdir()] == [earlier.name]


def test_a_backup_of_a_database_without_a_revision_prunes_nothing(tmp_path: Path) -> None:
    """A wrong APP_DATABASE_URL backs up an empty database every night; that must
    not age out the backups of the real one."""
    env = _env(tmp_path)
    sqlite3.connect(_db_path(env)).close()
    dest = tmp_path / "backups"
    dest.mkdir()
    earlier = dest / "osce-db-20260101T000000Z-0019.sqlite3"
    earlier.write_bytes(b"earlier")
    os.utime(earlier, (time.time() - 40 * 86400,) * 2)

    result = _run(env, "--dest", str(dest), "--prune-days", "30")

    assert result.returncode == 0, result.stderr
    assert earlier.exists()
    [error] = json.loads(result.stdout)["pruneErrors"]
    assert "no schema revision" in error and error in result.stderr


def test_prune_reports_a_file_it_cannot_delete_and_keeps_the_new_backup(tmp_path: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import backup_database

    old, new = (tmp_path / f"osce-db-{name}.sqlite3" for name in ("old", "new"))
    stuck = tmp_path / "osce-db-stuck.sqlite3"
    for path in (old, new, stuck):
        path.write_bytes(b"x")
        os.utime(path, (time.time() - 40 * 86400,) * 2)
    real_unlink = Path.unlink

    def unlink(self: Path, *args, **kwargs) -> None:
        if self == stuck:
            raise PermissionError(f"in use: {self}")
        real_unlink(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        errors = backup_database.prune(tmp_path, 30, keep=new)

    assert errors == [f"in use: {stuck}"]
    assert not old.exists() and new.exists() and stuck.exists()


def test_a_restore_survives_the_death_of_another_open_connection(tmp_path: Path) -> None:
    """The restored pages sit in the -wal while anything else has the database
    open. Deleting it threw them away on Linux and crashed on Windows."""
    env = _env(tmp_path)
    db_path = _db_path(env)
    _migrate(db_path)
    _insert_marker_row(db_path, "original")
    backup = _backup_of(env, tmp_path)
    _insert_marker_row(db_path, "added-after-backup")
    holder_code = (
        "import os, sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
        "c.execute(\"UPDATE sessions SET name = 'wal-only' WHERE name = 'added-after-backup'\"); c.commit(); "
        "print('open', flush=True); sys.stdin.read(); os._exit(1)"
    )
    holder = subprocess.Popen([sys.executable, "-c", holder_code, str(db_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        holder.stdout.readline()
        result = _restore(env, backup)
    finally:
        holder.communicate()  # end of stdin: it dies without closing the database

    assert result.returncode == 0, result.stderr
    assert _session_names(db_path) == ["original"]


def _tool(directory: Path, name: str, body: str) -> Path:
    """An executable stub called ``name`` that runs ``body`` as Python."""
    script = directory / f"{name}.py"
    script.write_text(body, encoding="utf-8")
    if os.name == "nt":
        stub = directory / f"{name}.cmd"
        stub.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        stub = directory / name
        stub.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        stub.chmod(0o755)
    return stub


@pytest.mark.parametrize("read_exit, apply_exit", [(1, 0), (0, 3), (0, 0)])
def test_postgres_restore_touches_the_database_once_in_one_transaction(
    tmp_path: Path, read_exit: int, apply_exit: int
) -> None:
    calls = tmp_path / "psql.json"
    restore = _tool(tmp_path, "pg_restore", f"""
import pathlib, sys
assert not any(a.startswith("--dbname") for a in sys.argv), "only psql may connect"
pathlib.Path(next(a[7:] for a in sys.argv if a.startswith("--file="))).write_text("RESTORE")
sys.exit({read_exit})
""")
    _tool(tmp_path, "psql", f"""
import json, pathlib, sys
files = [pathlib.Path(a[7:]).read_text() for a in sys.argv if a.startswith("--file=")]
pathlib.Path({str(calls)!r}).write_text(json.dumps([sys.argv[1:], files]))
print("noise that must not reach the JSON on stdout")
sys.exit({apply_exit})
""")
    dump = tmp_path / "x.dump"
    dump.write_bytes(b"dump")
    env = {
        **os.environ,
        "APP_DATABASE_URL": "postgresql+psycopg://user:s3cr3t@127.0.0.1:5999/db",
        "STORAGE_ROOT": str(tmp_path / "storage"),
        "PG_RESTORE_BIN": str(restore),
    }

    result = _run(env, "--restore", str(dump), "--confirm")

    if read_exit:
        assert not calls.exists(), "an unreadable dump must not reach the database"
    else:
        args, files = json.loads(calls.read_text())
        assert {"--single-transaction", "--set=ON_ERROR_STOP=1"} <= set(args)
        assert "DROP TABLE" in files[0] and files[1] == "RESTORE" and "alembic_version" in files[2]
        assert "s3cr3t" not in " ".join(args)
    if read_exit or apply_exit:
        assert result.returncode == 2
        assert "nothing was restored" in result.stderr and "Traceback" not in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["ok"] is True


# --- the real tools against a disposable PostgreSQL -------------------------


@pytest.fixture
def postgres(tmp_path: Path):
    """``(url, env)`` of a database of its own. Skips without a server or matching client tools."""
    server = os.environ.get("OSCE_TEST_POSTGRES_URL")
    if not server:
        pytest.skip("OSCE_TEST_POSTGRES_URL must point to a disposable PostgreSQL server")
    dump_bin = shutil.which(os.environ.get("PG_DUMP_BIN") or "pg_dump")
    if not dump_bin or not shutil.which(os.environ.get("PG_RESTORE_BIN") or "pg_restore"):
        pytest.skip("pg_dump and pg_restore are not installed")
    name = f"osce_restore_{os.getpid()}"
    admin = create_engine(server, isolation_level="AUTOCOMMIT")
    with admin.connect() as connection:
        major = int(connection.execute(text("SHOW server_version_num")).scalar_one()) // 10000
        version = subprocess.run([dump_bin, "--version"], capture_output=True, text=True).stdout
        if int(version.split()[2].split(".")[0]) < major:
            pytest.skip(f"{version.strip()} cannot dump a PostgreSQL {major} server")
        connection.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        connection.execute(text(f"CREATE DATABASE {name}"))
    url = make_url(server).set(database=name).render_as_string(hide_password=False)
    try:
        yield url, {**os.environ, "APP_DATABASE_URL": url, "STORAGE_ROOT": str(tmp_path / "storage")}
    finally:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        admin.dispose()


def _query(url: str, sql: str) -> list:
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            result = connection.execute(text(sql))
            return [row[0] for row in result] if result.returns_rows else []
    finally:
        engine.dispose()


def _add_asset(url: str, name: str) -> None:
    columns = "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = 'rubric_assets' AND is_nullable = 'NO'"
    engine = create_engine(url)
    with engine.begin() as connection:
        types = dict(connection.execute(text(columns)).fetchall())
        values = {
            column: "now()" if "time" in kind else "1" if "int" in kind else "'{}'" if "json" in kind else f"'{name}'"
            for column, kind in types.items()
        }
        connection.execute(text(f"INSERT INTO rubric_assets ({', '.join(values)}) VALUES ({', '.join(values.values())})"))
    engine.dispose()


TABLES = "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"


@pytest.mark.parametrize("dumped_at", ["head", "0016", "0010"])
def test_a_postgres_dump_replaces_the_database_even_from_an_older_schema(postgres, tmp_path: Path, dumped_at: str) -> None:
    url, env = postgres
    command.upgrade(_build_config(url), dumped_at)
    _add_asset(url, "original")
    dumped_tables = set(_query(url, TABLES))
    backup = _backup_of(env, tmp_path)
    command.upgrade(_build_config(url), "head")
    _add_asset(url, "added")

    result = _run(env, "--restore", str(backup), "--confirm")

    assert result.returncode == 0, result.stderr
    assert _query(url, "SELECT id FROM rubric_assets") == ["original"]
    assert set(_query(url, TABLES)) == dumped_tables
    command.upgrade(_build_config(url), "head")
    assert _query(url, "SELECT id FROM rubric_assets") == ["original"]


@pytest.mark.parametrize("dumped", ["empty", "foreign", "schema-only"])
def test_a_postgres_dump_that_is_not_a_migrated_database_leaves_the_live_data(postgres, tmp_path: Path, dumped: str) -> None:
    """Dropping every table is part of the restore, so a dump that brings none
    back erased the database and answered ok."""
    url, env = postgres
    if dumped == "foreign":
        _query(url, "CREATE TABLE wiki AS SELECT 1 AS id")
    if dumped == "schema-only":
        command.upgrade(_build_config(url), "head")
        _query(url, "DELETE FROM alembic_version")
    backup = _backup_of(env, tmp_path)
    if dumped == "schema-only":
        _query(url, "DROP SCHEMA public CASCADE")
        _query(url, "CREATE SCHEMA public")
    command.upgrade(_build_config(url), "head")
    _add_asset(url, "live")
    tables = set(_query(url, TABLES))

    result = _run(env, "--restore", str(backup), "--confirm")

    assert result.returncode == 2, result.stdout
    assert "alembic_version" in result.stderr and "nothing was restored" in result.stderr
    assert set(_query(url, TABLES)) == tables
    assert _query(url, "SELECT id FROM rubric_assets") == ["live"]


def test_a_postgres_dump_restores_into_the_schema_the_app_uses(postgres, tmp_path: Path) -> None:
    """The dump empties search_path, so the check must not look with that one."""
    url, env = postgres
    _query(url, "CREATE SCHEMA osce")
    _query(url, f"ALTER DATABASE {make_url(url).database} SET search_path = osce")
    command.upgrade(_build_config(url), "head")
    _add_asset(url, "original")
    backup = _backup_of(env, tmp_path)
    _add_asset(url, "added")

    result = _run(env, "--restore", str(backup), "--confirm")

    assert result.returncode == 0, result.stderr
    assert _query(url, "SELECT id FROM osce.rubric_assets") == ["original"]

    _query(url, "DROP SCHEMA osce CASCADE")  # a new server that has only the search_path
    assert _run(env, "--restore", str(backup), "--confirm").returncode == 0
    assert _query(url, "SELECT id FROM osce.rubric_assets") == ["original"]


def test_a_refused_restore_of_a_role_that_only_has_its_own_schema_keeps_the_data(postgres, tmp_path: Path) -> None:
    """The dump recreates the schema, which takes rights on the database;
    docs/deployment-vm.md says what to do instead."""
    url, env = postgres
    database = make_url(url).database
    role = f"{database}_app"
    _query(url, f"DROP ROLE IF EXISTS {role}")
    _query(url, f"CREATE ROLE {role} LOGIN PASSWORD 'pw'")
    try:
        _query(url, f"CREATE SCHEMA osce AUTHORIZATION {role}")
        _query(url, f"ALTER ROLE {role} IN DATABASE {database} SET search_path = osce")
        own = make_url(url).set(username=role, password="pw").render_as_string(hide_password=False)
        env = {**env, "APP_DATABASE_URL": own}
        command.upgrade(_build_config(own), "head")
        backup = _backup_of(env, tmp_path)
        _add_asset(own, "live")

        result = _run(env, "--restore", str(backup), "--confirm")

        assert result.returncode == 2
        assert "permission denied for database" in result.stderr and "nothing was restored" in result.stderr
        assert _query(own, "SELECT id FROM rubric_assets") == ["live"]
    finally:
        _query(url, f"DROP OWNED BY {role} CASCADE")
        _query(url, f"DROP ROLE {role}")


def test_a_postgres_dump_with_a_grant_to_a_role_this_server_lacks_restores(postgres, tmp_path: Path) -> None:
    url, env = postgres
    command.upgrade(_build_config(url), "head")
    _add_asset(url, "original")
    role = make_url(url).database + "_reader"
    _query(url, f"DROP ROLE IF EXISTS {role}")
    _query(url, f"CREATE ROLE {role}")
    try:
        _query(url, f"GRANT SELECT ON rubric_assets TO {role}")
        backup = _backup_of(env, tmp_path)
    finally:
        _query(url, f"DROP OWNED BY {role}")
        _query(url, f"DROP ROLE {role}")
    _add_asset(url, "added")

    result = _run(env, "--restore", str(backup), "--confirm")

    assert result.returncode == 0, result.stderr
    assert _query(url, "SELECT id FROM rubric_assets") == ["original"]


def test_a_truncated_postgres_dump_leaves_the_live_data(postgres, tmp_path: Path) -> None:
    url, env = postgres
    command.upgrade(_build_config(url), "head")
    _query(url, "CREATE TABLE padding AS SELECT i, md5(i::text) AS t FROM generate_series(1, 20000) i")
    _add_asset(url, "live")
    backup = _backup_of(env, tmp_path)
    content = backup.read_bytes()
    backup.write_bytes(content[: len(content) * 6 // 10])

    result = _run(env, "--restore", str(backup), "--confirm")

    assert result.returncode == 2
    assert "nothing was restored" in result.stderr
    assert _query(url, "SELECT id FROM rubric_assets") == ["live"]
    assert _query(url, "SELECT count(*) FROM padding") == [20000]
