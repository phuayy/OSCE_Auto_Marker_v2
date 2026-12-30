"""Consistent database backup and restore for the operator deploy script.

SQLite uses the sqlite3 online backup API (``Connection.backup``), which is
safe against a live WAL writer — a plain file copy is not (see
docs/deployment-vm.md "Backup and data retention"). PostgreSQL shells out to
``pg_dump``, ``pg_restore`` and ``psql``.

Exit codes:
  0  success
  1  backup produced but failed integrity_check (SQLite only)
  2  usage error (missing --confirm on restore, --prune-days below 1, a missing
     pg_dump/pg_restore/psql binary), or a restore that was refused or rolled
     back (an unreadable or corrupt backup, or one that is not a migrated
     database of this app): the database is unchanged
  5  SQLite restore refused because the API port is currently serving (use --force)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

ROOT_DIR = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT_DIR / "fastapi_backend"
sys.path.insert(0, str(BACKEND_DIR))

from app.core.asyncio_compat import configure_windows_selector_event_loop_policy  # noqa: E402
from app.core.config import server_bind_from_env, settings  # noqa: E402
from app.database.db_url import DatabaseUrlError  # noqa: E402
from app.database.migration_runner import to_sync_url  # noqa: E402
from app.database.orm import OrmDatabase  # noqa: E402

from sqlalchemy import create_engine, inspect, text  # noqa: E402

configure_windows_selector_event_loop_policy()

try:
    from run_api import port_already_serving
except Exception:  # noqa: BLE001 - fall back to a small local probe

    def port_already_serving(host: str, port: int) -> bool:
        import socket

        probe_host = "127.0.0.1" if host in {"0.0.0.0", ""} else host
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            try:
                return probe.connect_ex((probe_host, port)) == 0
            except OSError:
                return False


SCHEMA_VERSION = 1
# Each SQLite restore leaves a whole-database safety copy beside the live file;
# keeping a few covers "I restored the wrong backup, twice" without unbounded growth.
SAFETY_COPIES_KEPT = 3
FILENAME_PREFIX = "osce-db-"


class BackupError(RuntimeError):
    """Usage error; the CLI translates this to exit code 2."""


class MissingBinaryError(RuntimeError):
    """A required Postgres CLI tool is not on PATH; exit code 2."""


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _resolve_backend_and_url() -> tuple[str, str]:
    source = settings.resolved_database_source
    normalized_url = OrmDatabase._normalize_url(source)
    backend = "postgres" if normalized_url.startswith("postgresql") else "sqlite"
    return backend, normalized_url


def _current_revision(sync_url: str) -> list[str]:
    engine = create_engine(sync_url, future=True)
    try:
        with engine.connect() as connection:
            inspector = inspect(connection)
            if "alembic_version" not in set(inspector.get_table_names()):
                return []
            rows = connection.execute(text("SELECT version_num FROM alembic_version")).fetchall()
            return sorted({row[0] for row in rows})
    finally:
        engine.dispose()


def _revision_label(revisions: list[str]) -> str:
    return "+".join(revisions) if revisions else "norev"


def libpq_url_and_password(normalized_url: str) -> tuple[str, str | None]:
    """Strip the ``+driver`` suffix SQLAlchemy needs and pull the password out.

    ``pg_dump`` / ``pg_restore`` speak libpq URLs (``postgresql://...``), not
    SQLAlchemy's ``postgresql+psycopg://`` spelling, and the password must
    travel through the ``PGPASSWORD`` environment variable rather than the
    command line, where it would show up in a process listing and in shell
    history.

    ``urlsplit``'s ``.password`` (like ``.username`` and ``.hostname``) is
    deliberately NOT percent-decoded by Python's own urllib.parse — reading it
    returns the raw substring between the colon and ``@``. That is exactly
    right for the username, which stays in the URL string this function
    builds below and reaches libpq as part of it: libpq's own URI parser
    percent-decodes each component itself, so an encoded ``@`` or ``:`` in a
    username survives the round trip correctly as long as it is left alone
    here. The password gets no such second pass — it never goes back into a
    URL, only into ``PGPASSWORD`` — so it is decoded once, here, or a
    password containing a reserved URL character (``p%40ss`` for ``p@ss``)
    reaches ``PGPASSWORD`` still percent-encoded and authentication fails.
    """
    parsed = urlsplit(normalized_url)
    scheme = parsed.scheme.split("+", 1)[0]
    password = unquote(parsed.password) if parsed.password is not None else None
    username = parsed.username or ""
    hostname = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    userinfo = username
    if userinfo:
        userinfo = f"{userinfo}@"
    netloc = f"{userinfo}{hostname}{port}"
    libpq_url = urlunsplit((scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    return libpq_url, password


def _sqlite_path(normalized_url: str) -> Path:
    sync_url = to_sync_url(normalized_url)
    prefix = "sqlite:///"
    if not sync_url.startswith(prefix):
        raise BackupError(f"Expected a sqlite:/// URL, got: {sync_url}")
    return Path(sync_url[len(prefix) :])


def backup_sqlite(dest_dir: Path) -> dict:
    normalized_url = OrmDatabase._normalize_url(settings.resolved_database_source)
    live_path = _sqlite_path(normalized_url)
    if not live_path.exists():
        raise BackupError(f"SQLite database does not exist: {live_path}")

    sync_url = to_sync_url(normalized_url)
    revision = _current_revision(sync_url)
    dest_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{FILENAME_PREFIX}{_timestamp()}-{_revision_label(revision)}.sqlite3"
    dest_path = dest_dir / filename

    src_conn = sqlite3.connect(str(live_path))
    try:
        dst_conn = sqlite3.connect(str(dest_path))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()

    _assert_integrity_ok(dest_path)

    return {
        "schema": SCHEMA_VERSION,
        "backend": "sqlite",
        "path": str(dest_path),
        "sizeBytes": dest_path.stat().st_size,
        "revision": revision,
        "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _assert_integrity_ok(sqlite_path: Path) -> None:
    conn = sqlite3.connect(str(sqlite_path))
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()
    finally:
        conn.close()
    verdict = result[0] if result else None
    if verdict != "ok":
        raise RuntimeError(f"Backup failed integrity_check: {verdict!r}")


def backup_postgres(dest_dir: Path) -> dict:
    pg_dump_bin = os.environ.get("PG_DUMP_BIN", "").strip() or "pg_dump"
    resolved_bin = shutil.which(pg_dump_bin)
    if resolved_bin is None:
        raise MissingBinaryError(
            f"pg_dump binary not found ({pg_dump_bin!r}); set PG_DUMP_BIN or add it to PATH."
        )

    normalized_url = OrmDatabase._normalize_url(settings.resolved_database_source)
    sync_url = to_sync_url(normalized_url)
    revision = _current_revision(sync_url)
    libpq_url, password = libpq_url_and_password(normalized_url)

    dest_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{FILENAME_PREFIX}{_timestamp()}-{_revision_label(revision)}.dump"
    dest_path = dest_dir / filename

    env = dict(os.environ)
    if password:
        env["PGPASSWORD"] = password
    else:
        env.pop("PGPASSWORD", None)

    subprocess.run(
        [resolved_bin, "--format=custom", "--no-owner", f"--file={dest_path}", libpq_url],
        check=True,
        env=env,
    )

    return {
        "schema": SCHEMA_VERSION,
        "backend": "postgres",
        "path": str(dest_path),
        "sizeBytes": dest_path.stat().st_size,
        "revision": revision,
        "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def do_backup(dest_dir: Path) -> dict:
    backend, _ = _resolve_backend_and_url()
    if backend == "sqlite":
        return backup_sqlite(dest_dir)
    return backup_postgres(dest_dir)


def validate_sqlite_backup(backup_file: Path) -> None:
    """Refuse a file that cannot be this app's database before anything is overwritten.

    ``sqlite3.connect`` happily "opens" an empty file or a missing one, and a
    backup copied onto the live database would then replace it with nothing:
    the file must be non-empty, a SQLite database that passes
    ``integrity_check``, and carry an ``alembic_version`` row (every database
    this app has ever written does).
    """
    if backup_file.stat().st_size == 0:
        raise BackupError(f"Backup file is empty: {backup_file}")
    # mode=ro: validating must never create or modify the file being validated.
    conn = sqlite3.connect(f"{backup_file.resolve().as_uri()}?mode=ro", uri=True)
    try:
        try:
            verdict = conn.execute("PRAGMA integrity_check").fetchone()
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            revision_rows = (
                conn.execute("SELECT COUNT(*) FROM alembic_version").fetchone()[0] if "alembic_version" in tables else 0
            )
        except sqlite3.DatabaseError as exc:
            raise BackupError(f"Backup file is not a readable SQLite database ({exc}): {backup_file}") from exc
    finally:
        conn.close()
    if not verdict or verdict[0] != "ok":
        raise BackupError(f"Backup file failed integrity_check ({verdict[0] if verdict else 'no result'}): {backup_file}")
    if not revision_rows:
        raise BackupError(f"Backup file has no alembic_version row, so it is not an OSCE Marker database: {backup_file}")


def _safety_copy_sqlite(live_path: Path) -> Path | None:
    """Copy the current database aside, WAL contents included, before a restore replaces it.

    Uses the online backup API rather than a file copy, so rows still in
    ``-wal`` are in the copy. ``None`` when there is no current database.
    """
    if not live_path.exists():
        return None
    safety_path = live_path.with_name(f"{live_path.name}.pre-restore-{_timestamp()}.sqlite3")
    src_conn = sqlite3.connect(str(live_path))
    try:
        dst_conn = sqlite3.connect(str(safety_path))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    except sqlite3.DatabaseError as exc:
        safety_path.unlink(missing_ok=True)
        raise BackupError(f"Could not keep a safety copy of the current database ({exc}); nothing was restored.") from exc
    finally:
        src_conn.close()
    _assert_integrity_ok(safety_path)
    return safety_path


def _prune_safety_copies(live_path: Path, keep_path: Path | None) -> None:
    """Delete all but the newest SAFETY_COPIES_KEPT safety copies of this database (never ``keep_path``)."""
    # Timestamps are fixed-width UTC, so the name order is the age order.
    copies = sorted(live_path.parent.glob(f"{live_path.name}.pre-restore-*.sqlite3"), reverse=True)
    for stale in copies[SAFETY_COPIES_KEPT:]:
        if stale != keep_path:
            stale.unlink(missing_ok=True)


def restore_sqlite(backup_file: Path, *, force: bool) -> Path | None:
    """Restore ``backup_file`` over the live database; returns the safety copy of what it replaced."""
    if not backup_file.exists():
        raise BackupError(f"Backup file does not exist: {backup_file}")
    validate_sqlite_backup(backup_file)

    host, port = server_bind_from_env()
    if port_already_serving(host, port) and not force:
        raise PortServingError(
            f"The API appears to be serving on {host}:{port}. Stop it before restoring, "
            "or pass --force to restore anyway."
        )

    normalized_url = OrmDatabase._normalize_url(settings.resolved_database_source)
    live_path = _sqlite_path(normalized_url)
    live_path.parent.mkdir(parents=True, exist_ok=True)

    safety_path = _safety_copy_sqlite(live_path)

    backup_conn = sqlite3.connect(str(backup_file))
    try:
        # Connecting to the live path creates it if absent, which is fine —
        # ``backup()`` below overwrites whatever schema is there.
        live_conn = sqlite3.connect(str(live_path))
        try:
            backup_conn.backup(live_conn)
        finally:
            live_conn.close()
    finally:
        backup_conn.close()

    # Leave -wal/-shm alone: with another connection open (--force) the restored
    # pages are still in the -wal, and SQLite removes both on the last close.
    _assert_integrity_ok(live_path)
    _prune_safety_copies(live_path, safety_path)
    return safety_path


# The dump only drops what it contains. Tables a later migration added would stay
# behind, and their foreign keys and triggers would block dropping the older ones.
_DROP_ALL_TABLES_SQL = """\
DO $$
DECLARE name text;
BEGIN
  FOR name IN SELECT tablename FROM pg_tables WHERE schemaname = current_schema() LOOP
    EXECUTE format('DROP TABLE IF EXISTS %I CASCADE', name);
  END LOOP;
END $$;
"""

# The rule validate_sqlite_backup has, asked of the result inside the transaction:
# a dump of an empty or foreign database would leave nothing where the tables were.
# RESET, because the dump emptied search_path for its session.
_CHECK_RESTORED_SQL = """\
RESET search_path;
DO $$
BEGIN
  IF to_regclass('alembic_version') IS NOT NULL THEN
    PERFORM 1 FROM alembic_version;
    IF FOUND THEN RETURN; END IF;
  END IF;
  RAISE EXCEPTION 'the backup has no alembic_version row, so it is not an OSCE Marker database';
END $$;
"""


def restore_postgres(backup_file: Path) -> None:
    """Make the live database what the dump holds, or leave it exactly as it was.

    ``pg_restore`` first writes the whole dump out as SQL, so a truncated or
    corrupt one is refused before the database is touched; ``psql`` then drops
    the current tables, runs that SQL and checks the result in one transaction.
    ``pg_restore --single-transaction`` alone cannot restore a dump from an
    older schema: it stops on the first object a newer table depends on.
    Grants are left out (``--no-privileges``): one to a role this server lacks
    would undo the whole restore.
    """
    if not backup_file.exists():
        raise BackupError(f"Backup file does not exist: {backup_file}")

    pg_restore_bin = os.environ.get("PG_RESTORE_BIN", "").strip() or "pg_restore"
    resolved_bin = shutil.which(pg_restore_bin)
    if resolved_bin is None:
        raise MissingBinaryError(
            f"pg_restore binary not found ({pg_restore_bin!r}); set PG_RESTORE_BIN or add it to PATH."
        )
    # The psql beside pg_restore is the one that understands its output.
    psql_bin = shutil.which("psql", path=str(Path(resolved_bin).parent)) or shutil.which("psql")
    if psql_bin is None:
        raise MissingBinaryError(f"psql binary not found beside {resolved_bin} or on PATH.")

    normalized_url = OrmDatabase._normalize_url(settings.resolved_database_source)
    libpq_url, password = libpq_url_and_password(normalized_url)

    env = dict(os.environ)
    if password:
        env["PGPASSWORD"] = password
    else:
        env.pop("PGPASSWORD", None)

    with tempfile.TemporaryDirectory(prefix="osce-restore-") as work_dir:
        drop_script = Path(work_dir) / "drop.sql"
        drop_script.write_text(_DROP_ALL_TABLES_SQL, encoding="utf-8")
        restore_script = Path(work_dir) / "restore.sql"
        check_script = Path(work_dir) / "check.sql"
        check_script.write_text(_CHECK_RESTORED_SQL, encoding="utf-8")
        read = subprocess.run(
            [
                resolved_bin,
                "--clean",
                "--if-exists",
                "--no-owner",
                "--no-privileges",
                f"--file={restore_script}",
                str(backup_file),
            ],
            env=env,
        )
        if read.returncode != 0:
            raise BackupError(f"pg_restore could not read {backup_file} (exit {read.returncode}); nothing was restored.")
        applied = subprocess.run(
            [
                psql_bin,
                "--no-psqlrc",
                "--quiet",
                "--set=ON_ERROR_STOP=1",
                "--single-transaction",
                f"--dbname={libpq_url}",
                f"--file={drop_script}",
                f"--file={restore_script}",
                f"--file={check_script}",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
        )
        if applied.returncode != 0:
            raise BackupError(f"The restore failed and was rolled back (psql exit {applied.returncode}); nothing was restored.")


class PortServingError(RuntimeError):
    """Exit code 5: a live API is holding the SQLite file."""


def do_restore(backup_file: Path, *, force: bool) -> Path | None:
    """Restore into the live database; returns the SQLite safety copy (``None`` for PostgreSQL or a fresh restore)."""
    backend, _ = _resolve_backend_and_url()
    if backend == "sqlite":
        return restore_sqlite(backup_file, force=force)
    restore_postgres(backup_file)
    return None


def _prune_days(value: str) -> int:
    days = int(value)
    if days < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1 day, got {days}")
    return days


def prune(dest_dir: Path, days: int, *, keep: Path) -> list[str]:
    """Delete backups older than ``days`` (never ``keep``); returns what could not be deleted."""
    cutoff = time.time() - days * 86400
    errors: list[str] = []
    for entry in sorted(dest_dir.glob(f"{FILENAME_PREFIX}*")):
        try:
            if entry == keep or not entry.is_file() or entry.stat().st_mtime >= cutoff:
                continue
            entry.unlink()
        except OSError as exc:
            errors.append(str(exc))
            print(f"Could not prune: {exc}", file=sys.stderr)
        else:
            print(f"Pruned: {entry}", file=sys.stderr)
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dest", type=Path, help="Directory to write the backup file into.")
    parser.add_argument("--restore", type=Path, help="Backup file to restore into the live database.")
    parser.add_argument("--confirm", action="store_true", help="Required alongside --restore.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="SQLite restore only: proceed even if the API appears to be serving.",
    )
    parser.add_argument(
        "--prune-days",
        type=_prune_days,
        default=None,
        help="With --dest: delete backup files in dest older than this many days (at least 1).",
    )
    args = parser.parse_args()

    if args.restore is not None:
        if not args.confirm:
            print(
                "Refusing to restore without --confirm. This overwrites the live database; "
                "pass --confirm to proceed (and --force if the API is still serving a SQLite database).",
                file=sys.stderr,
            )
            return 2
        try:
            safety_copy = do_restore(args.restore, force=args.force)
        except PortServingError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 5
        except MissingBinaryError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except BackupError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        except DatabaseUrlError as exc:
            # A ValueError subclass, not a RuntimeError one -- caught here
            # explicitly rather than falling through to an uncaught
            # traceback. This must never back up (or restore into) a
            # different database than the app actually uses.
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(
            json.dumps(
                {
                    "schema": SCHEMA_VERSION,
                    "ok": True,
                    "restored": str(args.restore),
                    "safetyCopy": str(safety_copy) if safety_copy else None,
                }
            )
        )
        return 0

    if args.dest is None:
        print("Error: --dest is required unless --restore is given.", file=sys.stderr)
        return 2

    try:
        result = do_backup(args.dest)
    except MissingBinaryError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except BackupError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except DatabaseUrlError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        # Backup produced but failed integrity_check.
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.prune_days is not None:
        if result["revision"]:
            result["pruneErrors"] = prune(args.dest, args.prune_days, keep=Path(result["path"]))
        else:
            # An empty or wrong database, night after night, would age out every good backup.
            result["pruneErrors"] = ["the database has no schema revision, so no older backup was deleted"]
            print(f"Warning: {result['pruneErrors'][0]}", file=sys.stderr)

    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
