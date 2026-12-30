"""The Windows scripts run for real, under Windows PowerShell 5.1 (and pwsh when installed).

5.1 with ErrorActionPreference Stop turns one stderr line of a redirected
program into a terminating error, which no static check of the source shows.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests.test_backup_database import _insert_marker_row, _session_names

ROOT_DIR = Path(__file__).resolve().parents[2]
DEPLOY_WINDOWS = ROOT_DIR / "deploy" / "windows"

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="runs powershell.exe and robocopy")


@pytest.fixture(params=["powershell", "pwsh"])
def shell(request: pytest.FixtureRequest) -> str:
    if shutil.which(request.param) is None:
        pytest.skip(f"{request.param} is not installed")
    return request.param


@pytest.fixture
def host(tmp_path: Path):
    """A scratch host: its own venv, database, storage and backups; scripts/ forwards to this checkout."""
    repo = tmp_path / "repo"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(repo / ".venv")], check=True, timeout=120)
    (repo / "scripts").mkdir()
    real = ROOT_DIR / "scripts" / "backup_database.py"
    (repo / "scripts" / "backup_database.py").write_text(
        f"import runpy\nrunpy.run_path({str(real)!r}, run_name='__main__')\n", encoding="utf-8"
    )
    storage, backups = tmp_path / "storage", tmp_path / "backups"
    for path in (storage / "objects", backups / "db", backups / "storage"):
        path.mkdir(parents=True)
    config = json.loads((DEPLOY_WINDOWS / "host.config.example.json").read_text(encoding="utf-8"))
    config.update(
        repoDir=str(repo), backupsDir=str(backups), storageRoot=str(storage), deployLog=str(tmp_path / "deploy.jsonl")
    )
    (tmp_path / "host.json").write_text(json.dumps(config), encoding="utf-8")
    return tmp_path


def _environment(host: Path) -> dict[str, str]:
    site_packages = [path for path in sys.path if path.endswith("site-packages")]
    return {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(site_packages),
        "APP_DATABASE_URL": f"sqlite:///{(host / 'live.sqlite3').as_posix()}",
        "STORAGE_ROOT": str(host / "app-storage"),
    }


def _powershell(shell: str, host: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", *args],
        env=_environment(host),
        capture_output=True,
        text=True,
        timeout=180,
    )


def _in_module(shell: str, host: Path, script: str) -> subprocess.CompletedProcess:
    prelude = f"$ErrorActionPreference = 'Stop'; Import-Module '{DEPLOY_WINDOWS / 'OsceDeploy.psm1'}'; $repo = '{host / 'repo'}'; "
    return _powershell(shell, host, "-Command", prelude + script)


def _migrate(shell: str, host: Path) -> subprocess.CompletedProcess:
    # Deploy-Release.ps1's own call; alembic logs to stderr and exits 0.
    return _in_module(
        shell,
        host,
        "Invoke-OscePython -RepoDir $repo -Arguments @('-m', 'alembic', 'upgrade', 'head') "
        f"-WorkingDirectory '{ROOT_DIR / 'fastapi_backend'}' | Out-Null; 'migrated'",
    )


def _night(shell: str, host: Path) -> tuple[subprocess.CompletedProcess, dict]:
    result = _powershell(shell, host, "-File", str(DEPLOY_WINDOWS / "Backup-Osce.ps1"), "-HostConfig", str(host / "host.json"))
    lines = (host / "deploy.jsonl").read_text(encoding="utf-8-sig").splitlines()
    return result, json.loads(lines[-1])


def _old_dump(host: Path) -> Path:
    path = host / "backups" / "db" / "osce-db-20260101T000000Z-0019.sqlite3"
    path.write_bytes(b"old")
    os.utime(path, (time.time() - 60 * 86400,) * 2)
    return path


@windows_only
def test_a_migration_that_logs_to_stderr_does_not_fail_the_deploy(shell: str, host: Path) -> None:
    result = _migrate(shell, host)

    assert result.returncode == 0, result.stderr
    assert "migrated" in result.stdout


@windows_only
def test_a_failed_command_still_throws_with_what_it_printed_to_stderr(shell: str, host: Path) -> None:
    (host / "repo" / "scripts" / "fail.py").write_text(
        "import sys\nprint('the reason', file=sys.stderr)\nsys.exit(3)\n", encoding="utf-8"
    )
    result = _in_module(
        shell,
        host,
        "try { Invoke-OscePython -RepoDir $repo -Arguments @('scripts/fail.py'); 'no error' } catch { \"threw: $_\" }; "
        "try { Invoke-OsceRestoreDatabase -RepoDir $repo -BackupFile 'no-such-file'; 'no error' } catch { \"threw: $_\" }",
    )

    assert "no error" not in result.stdout
    assert "exit 3" in result.stdout and "the reason" in result.stdout
    assert "Backup file does not exist" in result.stdout


@windows_only
def test_a_python_that_cannot_start_stops_a_script_without_a_try(shell: str, host: Path) -> None:
    """The error was printed and the script went on with no output and no exit code."""
    (host / "repo" / ".venv" / "Scripts" / "python.exe").write_bytes(b"not a program")

    script = host / "caller.ps1"  # a file, like the real callers: its preferences do not reach the module
    script.write_text(
        f"$ErrorActionPreference = 'Stop'; Import-Module '{DEPLOY_WINDOWS / 'OsceDeploy.psm1'}'; & cmd /c exit 0\n"
        f"$result = Invoke-OscePython -RepoDir '{host / 'repo'}' -Arguments @('x')\n'went on'\n",
        encoding="utf-8",
    )

    result = _powershell(shell, host, "-File", str(script))

    assert result.returncode != 0
    assert "went on" not in result.stdout and "python.exe" in result.stderr


@windows_only
def test_the_drain_report_is_parsed_when_the_script_also_logs(shell: str, host: Path) -> None:
    (host / "repo" / "scripts" / "deploy_check.py").write_text(
        "import sys\nprint('a warning', file=sys.stderr)\nprint('{\"ok\": false}')\nsys.exit(3)\n", encoding="utf-8"
    )
    result = _in_module(
        shell,
        host,
        "$c = Invoke-OsceDeployCheck -RepoDir $repo -RequireDrained; \"exit=$($c.ExitCode) ok=$($c.Report.ok)\"",
    )

    assert result.returncode == 0, result.stderr
    assert "exit=3 ok=False" in result.stdout


@windows_only
def test_the_night_an_old_backup_is_pruned_still_mirrors_the_storage(shell: str, host: Path) -> None:
    _migrate(shell, host)
    old = _old_dump(host)
    (host / "storage" / "objects" / "today.mp4").write_bytes(b"video")

    result, entry = _night(shell, host)

    assert result.returncode == 0, result.stderr
    assert entry["result"] == "success"
    assert (host / "backups" / "storage" / "objects" / "today.mp4").exists()
    assert not old.exists()
    assert [str(path) for path in (host / "backups" / "db").iterdir()] == [entry["dbBackupPath"]], "one dump a night"


@windows_only
def test_a_prune_that_fails_is_reported_after_the_mirror_ran(shell: str, host: Path) -> None:
    _migrate(shell, host)
    (host / "storage" / "objects" / "today.mp4").write_bytes(b"video")

    with _old_dump(host).open("rb"):  # Windows refuses to delete an open file
        result, entry = _night(shell, host)

    assert result.returncode != 0
    assert "could not be cleared" in entry["error"] and "osce-db-20260101T000000Z" in entry["error"]
    assert (host / "backups" / "storage" / "objects" / "today.mp4").exists()


@windows_only
@pytest.mark.parametrize("storage", ["empty", "missing", "drive not mounted"])
def test_an_empty_storage_root_never_erases_the_mirror(shell: str, host: Path, storage: str) -> None:
    _migrate(shell, host)
    kept = host / "backups" / "storage" / "objects" / "student.mp4"
    kept.parent.mkdir()
    kept.write_bytes(b"video")
    if storage == "missing":
        shutil.rmtree(host / "storage")
    if storage == "drive not mounted":
        drive = next(f"{letter}:/" for letter in "QRSTUVWXYZ" if not os.path.exists(f"{letter}:/"))
        config = json.loads((host / "host.json").read_text(encoding="utf-8"))
        (host / "host.json").write_text(json.dumps({**config, "storageRoot": drive + "storage"}), encoding="utf-8")

    result, entry = _night(shell, host)

    assert kept.exists()
    assert result.returncode != 0
    assert entry["result"] == "failed" and "Refusing to mirror" in entry["error"]


@contextmanager
def _held_by_another_process(path: Path):
    """The lock the running API holds on its storage root, on any file."""
    code = (
        "import sys; from pathlib import Path; from app.core.single_instance import SingleInstanceLock; "
        "lock = SingleInstanceLock(Path(sys.argv[1])); lock.acquire(); print('held', flush=True); sys.stdin.read()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code, str(path)], cwd=ROOT_DIR / "fastapi_backend", stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as holder:
        assert holder.stdout.readline().strip() == b"held"
        yield
        holder.stdin.close()


def _expired_folder(host: Path) -> Path:
    folder = host / "backups" / "storage-removed" / "2026-01-01_023000"
    folder.mkdir(parents=True)
    (folder / "deleted-student.mp4").write_bytes(b"x")
    return folder


@windows_only
def test_a_backup_while_the_api_runs_succeeds(shell: str, host: Path) -> None:
    """The API locks storageRoot/run/api.lock while it is up, which is every night."""
    _migrate(shell, host)
    config = json.loads((host / "host.json").read_text(encoding="utf-8"))
    config["storageRoot"] = (host / "storage").as_posix() + "/"  # as people write it in JSON
    (host / "host.json").write_text(json.dumps(config), encoding="utf-8")
    (host / "storage" / "objects" / "run").mkdir()
    (host / "storage" / "objects" / "run" / "a.mp4").write_bytes(b"a")
    old_run = host / "backups" / "storage" / "run"  # from a night before run/ was left out
    old_run.mkdir()
    (old_run / "api.lock").write_bytes(b"1")

    with _held_by_another_process(host / "storage" / "run" / "api.lock"):
        result, entry = _night(shell, host)

    assert result.returncode == 0, entry
    assert _mirrored(host) == {"objects/run/a.mp4": b"a", "run/api.lock": b"1"}


@windows_only
def test_deleted_videos_expire_even_when_a_file_cannot_be_copied(shell: str, host: Path) -> None:
    _migrate(shell, host)
    expired = _expired_folder(host)

    with _held_by_another_process(host / "storage" / "objects" / "locked.bin"):
        result, entry = _night(shell, host)

    assert result.returncode != 0
    assert entry["result"] == "failed" and "robocopy exited" in entry["error"]
    assert not expired.exists()


@windows_only
@pytest.mark.parametrize("culture", ["ar-SA", "fa-IR", "th-TH"])
def test_a_removed_file_is_dated_in_the_same_calendar_everywhere(shell: str, host: Path, culture: str) -> None:
    (host / "backups" / "storage" / "gone.mp4").write_bytes(b"g")
    removed = host / "backups" / "storage-removed"
    result = _in_module(
        shell,
        host,
        f"[System.Threading.Thread]::CurrentThread.CurrentCulture = '{culture}'; "
        f"Move-OsceRemovedFiles -StorageRoot '{host / 'storage'}' -MirrorDir '{host / 'backups' / 'storage'}' -RemovedDir '{removed}'; "
        f"Remove-OsceExpiredFolders -RemovedDir '{removed}' -Days 30",
    )

    assert result.returncode == 0, result.stderr
    [folder] = removed.iterdir()
    assert folder.name.startswith(time.strftime("%Y-"))


def _restore_steps(host: Path, dump: str) -> str:
    """The commands of deploy/windows/README.md "Restoring a backup", on this host's paths."""
    text = (DEPLOY_WINDOWS / "README.md").read_text(encoding="utf-8").split("\n## Restoring a backup\n", 1)[1]
    block = text.split("```powershell\n", 1)[1].split("```", 1)[0]
    [removed] = (host / "backups" / "storage-removed").iterdir()
    lines = [line for line in block.splitlines() if not line.startswith(("Stop-Service", "Start-Service", "npm "))]
    steps = "\n".join(lines).replace("2026-12-23_023000", removed.name).replace("osce-db-20261222T183000Z-0019.sqlite3", Path(dump).name)
    for documented, here in (("E:\\osce-backups", "backups"), ("D:\\osce\\data\\storage", "storage"), ("D:\\osce\\app", "repo")):
        assert documented in steps
        steps = steps.replace(documented, str(host / here))
    return steps


@windows_only
@pytest.mark.parametrize("storage", ["kept", "lost"])
def test_the_documented_restore_ends_with_the_dump_not_the_mirrored_database(
    shell: str, host: Path, monkeypatch: pytest.MonkeyPatch, storage: str
) -> None:
    """SQLite lives inside storageRoot by default, so the mirror holds a newer copy of it."""
    database = host / "storage" / "database" / "osce_marker.sqlite3"
    monkeypatch.setenv("API_PORT", "18787")
    environment = _environment
    monkeypatch.setitem(
        globals(), "_environment", lambda at: {**environment(at), "APP_DATABASE_URL": f"sqlite:///{database.as_posix()}"}
    )
    database.parent.mkdir()
    _migrate(shell, host)
    _insert_marker_row(database, "monday")
    objects = host / "storage" / "objects"
    (objects / "a.mp4").write_bytes(b"a")
    (objects / "b.mp4").write_bytes(b"b")
    app = sqlite3.connect(database)  # the app is up: rows of the mirrored copy sit in its -wal
    try:
        app.execute("SELECT count(*) FROM sessions").fetchone()
        dump = _night(shell, host)[1]["dbBackupPath"]
        _insert_marker_row(database, "tuesday")
        (objects / "a.mp4").unlink()
        assert _night(shell, host)[1]["result"] == "success"
    finally:
        app.close()
    assert "database/osce_marker.sqlite3-wal" in _mirrored(host)
    if storage == "lost":
        shutil.rmtree(host / "storage")

    result = _powershell(shell, host, "-Command", _restore_steps(host, dump))

    assert _session_names(database) == ["monday"], result.stdout + result.stderr
    assert {path.name for path in objects.iterdir()} == {"a.mp4", "b.mp4"}
    assert not (host / "storage" / "run").exists()


def _removed(host: Path) -> dict[str, bytes]:
    """Relative path (without the dated folder) -> content of what left the mirror."""
    root = host / "backups" / "storage-removed"
    return {path.relative_to(root).as_posix().split("/", 1)[1]: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _mirrored(host: Path) -> dict[str, bytes]:
    root = host / "backups" / "storage"
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@windows_only
def test_a_file_deleted_from_storage_is_kept_in_a_dated_folder(shell: str, host: Path) -> None:
    _migrate(shell, host)
    objects = host / "storage" / "objects"
    deep = "x" * 100
    long_dir = "\\\\?\\" + str(objects / deep / deep / deep)  # longer than MAX_PATH in the mirror
    os.makedirs(long_dir)
    names = ["student [1] é.mp4", "read-only.mp4", "stays.mp4"]
    for name in names:
        (objects / name).write_bytes(name.encode())
    (objects / "read-only.mp4").chmod(0o444)
    Path(long_dir, "deep.mp4").write_bytes(b"deep")
    assert _night(shell, host)[0].returncode == 0

    shutil.rmtree("\\\\?\\" + str(objects / deep))
    (objects / names[0]).unlink()
    (objects / "read-only.mp4").chmod(0o666)
    (objects / "read-only.mp4").unlink()
    result, _ = _night(shell, host)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _mirrored(host) == {"objects/stays.mp4": b"stays.mp4"}
    root = Path("\\\\?\\" + str(host / "backups" / "storage-removed"))
    kept = {name: content for folder in root.iterdir() for base, _, files in os.walk(folder) for name in files
            for content in [Path(base, name).read_bytes()]}
    assert kept == {names[0]: names[0].encode(), "read-only.mp4": b"read-only.mp4", "deep.mp4": b"deep"}

    # A night long after: the folder goes, read-only and long paths included.
    [folder] = root.iterdir()
    folder.rename(root / "2026-01-01_023000")
    assert _night(shell, host)[0].returncode == 0
    assert list(root.iterdir()) == []


@windows_only
def test_a_file_removed_twice_in_one_day_keeps_both_versions(shell: str, host: Path) -> None:
    _migrate(shell, host)
    objects = host / "storage" / "objects"
    (objects / "stays.mp4").write_bytes(b"s")
    for content in (b"first", b"second"):
        (objects / "a.mp4").write_bytes(content)
        assert _night(shell, host)[0].returncode == 0
        (objects / "a.mp4").unlink()
        assert _night(shell, host)[0].returncode == 0

    root = host / "backups" / "storage-removed"
    assert sorted(path.read_bytes() for path in root.rglob("*.mp4")) == [b"first", b"second"]


@windows_only
def test_a_file_that_cannot_be_moved_stays_in_the_mirror_and_new_videos_are_still_copied(shell: str, host: Path) -> None:
    _migrate(shell, host)
    mirror = host / "backups" / "storage"
    (mirror / "gone-1.mp4").write_bytes(b"1")
    (mirror / "gone-2.mp4").write_bytes(b"2")
    (host / "storage" / "objects" / "today.mp4").write_bytes(b"video")

    with (mirror / "gone-1.mp4").open("rb"):  # Windows refuses to move an open file
        result, entry = _night(shell, host)

    assert result.returncode != 0
    assert "gone-1.mp4" in entry["error"]
    assert _mirrored(host) == {"gone-1.mp4": b"1", "objects/today.mp4": b"video"}
    assert _removed(host) == {"gone-2.mp4": b"2"}

    assert _night(shell, host)[0].returncode == 0
    assert _removed(host) == {"gone-1.mp4": b"1", "gone-2.mp4": b"2"}


@windows_only
def test_a_folder_and_a_file_that_swap_places_are_both_mirrored(shell: str, host: Path) -> None:
    """An emptied folder left in the mirror blocked the file of its name every
    night, robocopy exited 4, and the run said success."""
    _migrate(shell, host)
    objects = host / "storage" / "objects"
    (objects / "was-folder" / "inner").mkdir(parents=True)
    (objects / "was-folder" / "inner" / "a.mp4").write_bytes(b"a")
    (objects / "was-file").write_bytes(b"f")
    assert _night(shell, host)[0].returncode == 0
    subprocess.run(["attrib", "+R", str(host / "backups" / "storage" / "objects" / "was-folder")], check=True)

    shutil.rmtree(objects / "was-folder")
    (objects / "was-folder").write_bytes(b"now a file")
    (objects / "was-file").unlink()
    (objects / "was-file").mkdir()
    (objects / "was-file" / "b.mp4").write_bytes(b"b")
    result, entry = _night(shell, host)

    assert result.returncode == 0, entry
    assert _mirrored(host) == {"objects/was-folder": b"now a file", "objects/was-file/b.mp4": b"b"}
    assert _removed(host) == {"objects/was-folder/inner/a.mp4": b"a", "objects/was-file": b"f"}


@windows_only
def test_a_file_robocopy_could_not_place_fails_the_backup(shell: str, host: Path) -> None:
    _migrate(shell, host)
    blocked = host / "backups" / "storage" / "objects" / "name" / "held.mp4"
    blocked.parent.mkdir(parents=True)
    blocked.write_bytes(b"old")
    (host / "storage" / "objects" / "name").write_bytes(b"new")

    with blocked.open("rb"):  # Windows refuses to move an open file, so its folder stays
        result, entry = _night(shell, host)

    assert result.returncode != 0
    assert entry["result"] == "failed" and "robocopy exited" in entry["error"] and "held.mp4" in entry["error"]


@windows_only
def test_a_folder_the_backup_may_not_read_is_not_taken_for_deleted(shell: str, host: Path) -> None:
    _migrate(shell, host)
    private = host / "storage" / "objects" / "private"
    private.mkdir()
    (private / "a.mp4").write_bytes(b"a")
    (host / "storage" / "objects" / "b.mp4").write_bytes(b"b")
    assert _night(shell, host)[0].returncode == 0
    mirrored = _mirrored(host)
    user = f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}"

    def icacls(path: Path, *args: str) -> None:
        subprocess.run(["icacls", str(path), *args], check=True, capture_output=True)

    # Nothing wider: denying R also denies what icacls needs to take the deny back.
    icacls(private / "a.mp4", "/deny", f"{user}:(RA)")
    icacls(private, "/deny", f"{user}:(RD)")
    try:
        try:
            os.listdir(private)
        except PermissionError:
            pass
        else:
            pytest.skip("this account reads past a deny (an elevated administrator, as on a CI runner)")
        failures = _in_module(
            shell,
            host,
            f"Move-OsceRemovedFiles -StorageRoot '{host / 'storage'}' -MirrorDir '{host / 'backups' / 'storage'}' "
            f"-RemovedDir '{host / 'backups' / 'storage-removed'}'",
        )
    finally:
        icacls(private, "/remove:d", user)
        icacls(private / "a.mp4", "/remove:d", user)

    assert _mirrored(host) == mirrored
    assert "a.mp4" in failures.stdout and "denied" in failures.stdout


@windows_only
def test_only_expired_folders_the_backup_made_are_pruned(shell: str, host: Path) -> None:
    _migrate(shell, host)
    root = host / "backups" / "storage-removed"
    recent = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(time.time() - 29 * 86400))
    expired = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(time.time() - 31 * 86400))
    for name in (recent, expired, "2020-01-01 my own copy"):
        (root / name).mkdir(parents=True)
        (root / name / "a.mp4").write_bytes(b"a")

    assert _night(shell, host)[0].returncode == 0

    assert {path.name for path in root.iterdir()} == {recent, "2020-01-01 my own copy"}


@windows_only
@pytest.mark.parametrize("days", [0, -1, None])
def test_a_retention_below_one_day_prunes_nothing(shell: str, host: Path, days: int | None) -> None:
    _migrate(shell, host)
    old = _old_dump(host)
    removed = host / "backups" / "storage-removed" / "2026-01-01_023000"
    removed.mkdir(parents=True)
    config = json.loads((host / "host.json").read_text(encoding="utf-8"))
    (host / "host.json").write_text(json.dumps({**config, "backupRetentionDays": days}), encoding="utf-8")

    result, entry = _night(shell, host)

    assert result.returncode != 0 and entry["result"] == "failed"
    assert old.exists() and removed.exists()


@windows_only
def test_a_first_backup_of_an_empty_storage_root_succeeds(shell: str, host: Path) -> None:
    _migrate(shell, host)

    result, entry = _night(shell, host)

    assert result.returncode == 0, result.stderr
    assert entry["result"] == "success"


def test_native_stderr_is_only_redirected_where_it_cannot_throw() -> None:
    for path in [*DEPLOY_WINDOWS.glob("*.ps1"), *DEPLOY_WINDOWS.glob("*.psm1")]:
        source = path.read_text(encoding="utf-8")
        for match in re.finditer(r"2>(&1|\s*\$null)", source):
            body = source[source.rindex("\nfunction ", 0, match.start()) : match.start()]
            assert "$ErrorActionPreference = 'Continue'" in body, f"{path.name}: {match.group()} under 'Stop'"
