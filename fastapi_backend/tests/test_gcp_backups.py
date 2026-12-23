"""deploy/gcp: the daily snapshots of the VM's disk, from setup.sh to teardown.sh.

Both scripts run against a fake ``gcloud`` that keeps the project's schedule,
disks and snapshots as files, and refuses what the real one refuses: a second
schedule of the same name, attaching a schedule twice, deleting one that a
disk still uses.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

GCP = Path(__file__).resolve().parents[2] / "deploy" / "gcp"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash is required")

FAKE_GCLOUD = r"""#!/bin/bash
S="$SANDBOX"
args="$*"
echo "$args" >>"$S/calls"
fail() { echo "ERROR: $1" >&2; exit 1; }
after() { local want="$1"; shift; while (($#)); do [[ "$1" == "$want" ]] && { echo "$2"; return; }; shift; done; }
IFS='|' read -ra refused <<<"${REFUSE:-}"
for r in "${refused[@]}"; do [[ "$args" == *"$r"* ]] && fail "Required permission is missing"; done
# UNREACHABLE=zone: gcloud lists the other zones, warns and exits 0, unless compute/allow_partial_error
# is false. IGNORES_PROPERTY=1 is a gcloud that does not know that property.
unreachable() {
  [[ "${UNREACHABLE:-}" == "$1" && "$args" == *"${UNREACHABLE_IN:-list}"* ]] || return 1
  [[ -n "${IGNORES_PROPERTY:-}" || "${CLOUDSDK_COMPUTE_ALLOW_PARTIAL_ERROR:-true}" == true ]] ||
    fail "Some requests did not succeed: the scope 'projects/p/zones/$1' is not reachable."
  echo "WARNING: Some requests did not succeed. The scope 'projects/p/zones/$1' is not reachable." >&2
}
case "$args" in
  *"auth list"*) echo me@example.org ;;
  *"projects describe"*) echo 123 ;;
  *"accelerator-types list"*) unreachable far-1-a; echo r-1-a ;;
  *"storage cat"*) [[ -f "$S/config" ]] || exit 1; cat "$S/config" ;;
  *"storage buckets describe"*) [[ -f "$S/config" ]] || fail "not found" ;;
  *"storage cp"*"/config.env") cp "$4" "$S/config" ;;
  *"storage rm"*"-osce-deploy") rm -f "$S/config" ;;
  *"resource-policies describe"*) [[ -f "$S/schedule" ]] || fail "was not found" ;;
  *"resource-policies create"*)
    [[ ! -f "$S/schedule" ]] || fail "already exists"
    after --max-retention-days "$@" >"$S/schedule" ;;
  *"resource-policies update"*) after --max-retention-days "$@" >"$S/schedule" ;;
  *"resource-policies list"*) [[ ! -f "$S/schedule" ]] || echo r-1 ;;
  *"resource-policies delete"*)
    [[ -f "$S/schedule" ]] || fail "was not found"
    ! grep -qrx osce-marker-daily "$S/disks" || fail "is already being used by a disk"
    rm "$S/schedule" ;;
  *"disks describe"*)
    disk="$(after describe "$@")"
    [[ -f "$S/disks/$disk" && "$(after --zone "$@")" == "$(cat "$S/zone")" ]] || fail "was not found"
    if [[ "$args" == *"value(id)"* ]]; then cat "$S/ids/$disk"; else cat "$S/disks/$disk"; fi ;;
  *"disks list"*)
    unreachable far-1-a
    if unreachable "$(cat "$S/zone")"; then exit 0; fi
    for disk in $(ls "$S/disks"); do
      printf '%s\t%s\t%s\t%s\n' "$disk" "$(cat "$S/zone")" "$(sed 's|^|https://x/regions/r-1/resourcePolicies/|' "$S/disks/$disk" | paste -sd';')" "$(cat "$S/users/$disk" 2>/dev/null)" |
        if [[ "$args" == *users* ]]; then cat; else cut -f1-3; fi
    done ;;
  *"disks add-resource-policies"*)
    disk="$S/disks/$(after add-resource-policies "$@")"
    ! grep -qx osce-marker-daily "$disk" || fail "already attached"
    [[ -f "$S/schedule" ]] || fail "was not found"
    after --resource-policies "$@" >>"$disk" ;;
  *"instances describe"*"disks.source"*) cat "$S/vm" ;;
  *"instances list"*) if [[ "$args" != *--zones* ]]; then unreachable far-1-a; fi; if unreachable "$(cat "$S/zone")"; then exit 0; fi ;;&
  *"instances list"*"disks.source"*) [[ ! -f "$S/vm" || "$(after --zones "$@")" != "$(cat "$S/zone")" ]] || cat "$S/vm" ;;
  *"instances list"*) [[ ! -f "$S/vm" ]] || cat "$S/zone" ;;
  *"instances describe"*"value(status)"*) echo TERMINATED ;;
  *"instances describe"*) [[ -f "$S/vm" && "$(after --zone "$@")" == "$(cat "$S/zone")" ]] || fail "was not found" ;;
  *"instances create"*) echo osce-marker >"$S/vm"; touch "$S/disks/osce-marker"; echo 222 >"$S/ids/osce-marker" ;;
  *"instances delete"*)
    [[ -z "${VM_VANISHES:-}" ]] || rm -f "$S/vm"
    [[ -f "$S/vm" && "$(after --zone "$@")" == "$(cat "$S/zone")" ]] || fail "was not found"
    [[ "$args" == *"--keep-disks"* ]] || for disk in $(cat "$S/vm"); do rm "$S/disks/$disk"; done
    rm "$S/vm" ;;
  *"snapshots list"*)
    [[ "$args" == *"--filter=labels.osce_backup=daily"* ]] || fail "lists snapshots that are not ours"
    for s in $(ls "$S/snapshots" | grep -v by-hand); do printf '%s\t%s\n' "$s" "$(cat "$S/snapshots/$s")"; done ;;
  *"snapshots delete"*) rm "$S/snapshots/$(after delete "$@")" ;;
esac
exit 0
"""


class Project:
    def __init__(self, root: Path) -> None:
        self.root = root
        for name in ("bin", "disks", "ids", "users", "snapshots", "home"):
            (root / name).mkdir()
        (root / "bin" / "gcloud").write_text(FAKE_GCLOUD, newline="\n")
        (root / "bin" / "gcloud").chmod(0o755)
        (root / "zone").write_text("r-1-a")
        (root / "config").write_text("PROJECT=p\nREGION=r-1\nZONE=r-1-a\nINSTANCE=osce-marker\n", newline="\n")

    def with_vm(self, *disks: str) -> Project:
        disks = disks or ("osce-marker",)
        (self.root / "vm").write_text("\n".join(disks) + "\n", newline="\n")
        for number, disk in enumerate(disks):
            (self.root / "disks" / disk).touch()
            (self.root / "ids" / disk).write_text(str(222 + number))
        return self

    def with_kept_disk(self, name: str) -> Project:
        """A disk no VM has any more, still backed up."""
        (self.root / "disks" / name).write_text("osce-marker-daily\n", newline="\n")
        return self

    def _run(self, body: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        driver = self.root / "driver.sh"
        driver.write_text(
            f'export SANDBOX="{self.root.as_posix()}" HOME="{(self.root / "home").as_posix()}"\n'
            f'export PATH="$(cd "$SANDBOX/bin" && pwd):$PATH"\n' + textwrap.dedent(body),
            newline="\n",
        )
        return subprocess.run([BASH, str(driver)], capture_output=True, text=True, encoding="utf-8", timeout=60,
                              env={**os.environ, **env})

    def setup(self, body: str = "ensure_vm", **env: str) -> subprocess.CompletedProcess[str]:
        """The step setup.sh and ``setup.sh --update`` share."""
        return self._run(
            f"""
            export OSCE_SETUP_SOURCE_ONLY=1
            source "{(GCP / 'setup.sh').as_posix()}"
            PROJECT=p REGION=r-1 ZONE=r-1-a INSTANCE=osce-marker MACHINE_PROFILES=g2-standard-8 STATIC_IP=1.2.3.4
            DISK_SIZE_GB=200 BUNDLE_URI=gs://b/x DATABASE=postgres IDLE_MINUTES=30 ADMIN_EMAIL=a@b
            choose_image() {{ IMAGE_PROJECT=i IMAGE_FAMILY=f; }}
            {body}
            """,
            env,
        )

    def teardown(self, *flags: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self._run(f'bash "{(GCP / "teardown.sh").as_posix()}" --project p --yes {" ".join(flags)}\n', env)

    def calls(self, needle: str) -> list[str]:
        return [line for line in (self.root / "calls").read_text().splitlines() if needle in line]

    def schedules_on(self, disk: str) -> list[str]:
        return (self.root / "disks" / disk).read_text().split()

    def retention(self) -> str | None:
        path = self.root / "schedule"
        return path.read_text().strip() if path.exists() else None

    def snapshots(self) -> list[str]:
        return sorted(path.name for path in (self.root / "snapshots").iterdir())

    def took_snapshots(self, *names: str, disk_id: str = "222") -> None:
        for name in names or ("day-1", "day-2", "by-hand"):
            (self.root / "snapshots" / name).write_text(disk_id)


@pytest.fixture()
def project(tmp_path: Path) -> Project:
    return Project(tmp_path)


# --- setup.sh ------------------------------------------------------------------


def test_a_new_vm_gets_a_daily_backup(project: Project) -> None:
    result = project.setup()
    assert result.returncode == 0, result.stderr
    assert project.schedules_on("osce-marker") == ["osce-marker-daily"]
    assert 7 <= int(project.retention() or 0) <= 14
    [create] = project.calls("resource-policies create snapshot-schedule")
    for flag in ("--daily-schedule", "--start-time 18:00", "--region r-1", "--storage-location r-1",
                 "--on-source-disk-delete apply-retention-policy", "--snapshot-labels osce_backup=daily"):
        assert flag in create


def test_an_existing_deployment_gets_it_on_its_next_run_and_a_rerun_changes_nothing(project: Project) -> None:
    project.with_vm("osce-marker", "data")
    for _ in range(3):
        result = project.setup()
        assert result.returncode == 0, result.stderr
        assert "!" not in result.stderr
        assert project.schedules_on("osce-marker") == ["osce-marker-daily"]
        assert project.schedules_on("data") == ["osce-marker-daily"]
    assert len(project.calls("resource-policies create")) == 1
    assert len(project.calls("add-resource-policies")) == 2


def test_the_operators_own_schedule_stays_on_the_disk(project: Project) -> None:
    project.with_vm()
    (project.root / "disks" / "osce-marker").write_text("mine\n", newline="\n")
    assert project.setup().returncode == 0
    assert project.schedules_on("osce-marker") == ["mine", "osce-marker-daily"]


def test_a_changed_retention_reaches_an_existing_schedule(project: Project) -> None:
    project.with_vm()
    project.setup()
    result = project.setup("OSCE_SNAPSHOT_DAYS=7; ensure_vm")
    assert project.retention() == "7"
    # Google does not shorten the life of a backup that exists.
    assert "each new backup is kept 7 days" in result.stdout and "earlier ones keep" in result.stdout


@pytest.mark.parametrize("refused", ["resource-policies create", "resource-policies update", "add-resource-policies", "disks.source"])
def test_a_backup_that_cannot_be_set_up_is_said_and_does_not_stop_the_setup(project: Project, refused: str) -> None:
    project.with_vm()
    if refused.endswith("update"):
        project.setup()
    result = project.setup("ensure_vm; echo reached the end", REFUSE=refused)
    assert result.returncode == 0, result.stderr
    assert "reached the end" in result.stdout
    assert "Required permission is missing" in result.stderr and "Could not" in result.stderr


# --- teardown.sh ---------------------------------------------------------------


def test_teardown_removes_the_schedule_and_its_snapshots_and_leaves_other_ones(project: Project) -> None:
    project.setup()
    project.took_snapshots()
    result = project.teardown()
    assert result.returncode == 0, result.stderr
    assert "daily backups are deleted" in result.stdout and "recycle bin" in result.stdout
    assert project.retention() is None
    assert project.snapshots() == ["by-hand"]
    assert "keep costing money" not in result.stdout


def test_keep_disk_keeps_the_backups_expiring_and_a_later_teardown_leaves_them_too(project: Project) -> None:
    project.setup()
    project.took_snapshots()
    result = project.teardown("--keep-disk")
    assert result.returncode == 0, result.stderr
    for _ in range(2):
        # Without the schedule the backups would stay, and bill, for ever.
        assert project.retention() is not None
        assert project.schedules_on("osce-marker") == ["osce-marker-daily"]
        assert len(project.snapshots()) == 3
        for command in ("disks delete osce-marker --zone r-1-a", "resource-policies delete osce-marker-daily --region r-1",
                        "snapshots list --filter=labels.osce_backup=daily"):
            assert f"gcloud compute {command}" in result.stdout
        result = project.teardown()
        assert result.returncode == 0, result.stderr
        assert "keep costing money" in result.stdout and "day-1" in result.stdout


def test_teardown_leaves_the_backups_of_an_earlier_disk_of_the_same_name(project: Project) -> None:
    project.setup()
    project.took_snapshots()
    project.took_snapshots("earlier-1", "earlier-2", disk_id="111")
    result = project.teardown()
    assert result.returncode == 0, result.stderr
    assert project.snapshots() == ["by-hand", "earlier-1", "earlier-2"]
    assert "earlier-1" in result.stdout and "earlier-2" in result.stdout
    assert project.retention() is not None   # they still have to expire


def test_after_a_restore_the_disk_in_use_and_the_old_copy_are_told_apart(project: Project) -> None:
    project.with_vm("osce-marker-restored").with_kept_disk("osce-marker")
    project.setup()
    kept = project.teardown("--keep-disk")
    assert kept.returncode == 0, kept.stderr
    for disk in ("osce-marker-restored", "osce-marker"):
        assert f"gcloud compute disks delete {disk} --zone r-1-a" in kept.stdout
    project.with_vm("osce-marker-restored")
    assert project.teardown().returncode == 0
    assert [path.name for path in (project.root / "disks").iterdir()] == ["osce-marker"]


def test_teardown_of_a_deployment_that_never_had_backups_is_not_a_failure(project: Project) -> None:
    project.with_vm()
    result = project.teardown()
    assert result.returncode == 0, result.stderr
    # Nor is running it again with nothing left to find.
    again = project.teardown()
    assert again.returncode == 0, again.stderr


@pytest.mark.parametrize("refused", ["snapshots list", "snapshots delete", "resource-policies list", "resource-policies delete"])
def test_backups_left_behind_are_reported_and_a_second_run_removes_them(project: Project, refused: str) -> None:
    project.setup()
    project.took_snapshots()
    result = project.teardown(REFUSE=refused)
    assert result.returncode == 1
    assert "backup" in result.stderr
    assert project.retention() is not None
    again = project.teardown()
    assert again.returncode == 0, again.stderr
    assert project.snapshots() == ["by-hand"]
    assert project.retention() is None


@pytest.mark.parametrize("refused", ["instances delete", "disks describe", "instances list"])
def test_no_backup_is_deleted_of_a_disk_teardown_did_not_see_go(project: Project, refused: str) -> None:
    project.setup()
    project.took_snapshots()
    result = project.teardown(REFUSE=refused)
    assert result.returncode == 1
    assert len(project.snapshots()) == 3
    assert project.retention() is not None
    # A second run may not know whose they are. Then it names them.
    again = project.teardown()
    assert project.snapshots() == ["by-hand"] or "daily backup day-1" in again.stdout


# --- the disk with all the data, however the VM went ---------------------------


def _without_backups(project: Project) -> Project:
    """Set up before the daily backups existed, or when they could not be turned on."""
    return project.with_vm()


def test_a_disk_kept_without_backups_is_still_named_by_a_later_teardown(project: Project) -> None:
    _without_backups(project)
    kept = project.teardown("--keep-disk")
    assert "gcloud compute disks delete osce-marker --zone r-1-a" in kept.stdout
    later = project.teardown()
    assert later.returncode == 0, later.stderr
    assert "disk osce-marker in r-1-a" in later.stdout and "keep costing money" in later.stdout
    assert project.schedules_on("osce-marker") == []


def test_a_disk_left_by_a_vm_deleted_in_the_console_is_named(project: Project) -> None:
    _without_backups(project)
    (project.root / "vm").unlink()
    result = project.teardown()
    assert result.returncode == 0, result.stderr
    assert "disk osce-marker in r-1-a" in result.stdout
    assert "Deleted VM" not in result.stdout and "Disk osce-marker is deleted" not in result.stdout
    assert "no disk is deleted" in result.stdout


def test_a_vm_in_another_zone_than_the_saved_one_is_found_and_deleted(project: Project) -> None:
    _without_backups(project)
    (project.root / "zone").write_text("r-1-b")
    result = project.teardown()
    assert result.returncode == 0, result.stderr
    assert "(r-1-b)" in result.stdout and "Disk osce-marker is deleted" in result.stdout
    assert not (project.root / "vm").exists() and not list((project.root / "disks").iterdir())


def test_backups_stay_when_someone_else_kept_the_disk_meanwhile(project: Project) -> None:
    project.setup()
    project.took_snapshots()
    result = project.teardown(VM_VANISHES="1")
    assert result.returncode == 0, result.stderr
    assert len(project.snapshots()) == 3 and project.retention() is not None
    assert "is deleted" not in result.stdout.split("Removing the VM")[1]
    assert "disk osce-marker in r-1-a" in result.stdout and "daily backup day-1" in result.stdout


def test_a_disk_that_may_not_be_the_markers_is_named_but_no_command_deletes_it(project: Project) -> None:
    project.setup()
    project.took_snapshots()
    for disk, user in (("restored-under-another-name", ""), ("someone-elses", "their-vm")):
        (project.root / "disks" / disk).touch()
        (project.root / "users" / disk).write_text(user)
    result = project.teardown()
    assert result.returncode == 0, result.stderr
    assert "disk restored-under-another-name in r-1-a" in result.stdout
    assert "disk someone-elses in r-1-a, in use by VM their-vm" in result.stdout
    assert "may be" in result.stdout
    for disk in ("restored-under-another-name", "someone-elses"):
        assert f"disks delete {disk}" not in result.stdout
        assert (project.root / "disks" / disk).exists()
    # They hold nothing back that is the marker's.
    assert project.snapshots() == ["by-hand"] and project.retention() is None


def test_the_closing_list_mentions_snapshots_taken_by_hand_and_the_recycle_bin(project: Project) -> None:
    project.setup()
    project.took_snapshots()
    kept = project.teardown("--keep-disk")
    assert "recycle bin" in kept.stdout.split("snapshots delete NAME")[1]
    assert "taken by hand" in project.teardown().stdout


@pytest.mark.parametrize("refused", ["instances list", "addresses list", "run services list"])
def test_what_could_not_be_looked_for_is_not_reported_as_done(project: Project, refused: str) -> None:
    (project.root / "config").unlink()
    result = project.teardown(REFUSE=refused)
    assert result.returncode == 1
    assert "Could not look for" in result.stderr


# --- a zone that does not answer, which gcloud leaves out of a list and exits 0 ---

OLD_GCLOUD = {"IGNORES_PROPERTY": "1"}


@pytest.mark.parametrize("gcloud", [{}, OLD_GCLOUD], ids=["", "gcloud ignores the property"])
@pytest.mark.parametrize("refused", ["instances delete", "instances describe|instances delete"])
def test_a_vm_whose_zone_does_not_answer_is_not_taken_for_gone(project: Project, gcloud: dict[str, str], refused: str) -> None:
    project.setup()
    project.took_snapshots()
    result = project.teardown(UNREACHABLE="r-1-a", REFUSE=refused, **gcloud)
    assert result.returncode == 1
    assert project.calls("instances delete osce-marker --zone r-1-a")
    assert "no such VM" not in result.stdout and "No VM named" not in result.stdout
    assert len(project.snapshots()) == 3 and project.retention() is not None
    # The zone answers again: the settings are still there, and the VM goes.
    assert (project.root / "home" / ".osce-gcp" / "p.env").exists() or (project.root / "config").exists()
    project.teardown()
    assert not (project.root / "vm").exists() and not (project.root / "disks" / "osce-marker").exists()


@pytest.mark.parametrize("gcloud", [{}, OLD_GCLOUD], ids=["", "gcloud ignores the property"])
def test_a_disk_missing_from_the_list_is_not_deleted_until_google_says_so(project: Project, gcloud: dict[str, str]) -> None:
    project.setup()
    project.took_snapshots()
    zone_drops_out = {"UNREACHABLE": "r-1-a", "UNREACHABLE_IN": "disks list", **gcloud}
    refused = project.teardown(REFUSE="instances delete", **zone_drops_out)
    assert refused.returncode == 1
    vanished = project.teardown(VM_VANISHES="1", **zone_drops_out)
    for result in (refused, vanished):
        assert "Disk osce-marker is deleted" not in result.stdout
        assert "disk osce-marker in r-1-a" in result.stdout
    assert len(project.snapshots()) == 3 and project.retention() is not None


@pytest.mark.parametrize("asked_again", ["disks describe osce-marker --zone r-1-a --format=value(name)"])
def test_a_disk_google_does_not_answer_for_is_not_deleted_either(project: Project, asked_again: str) -> None:
    project.setup()
    project.took_snapshots()
    result = project.teardown(REFUSE=asked_again)
    assert result.returncode == 1
    assert "Disk osce-marker is deleted" not in result.stdout and "Could not check" in result.stderr
    assert len(project.snapshots()) == 3 and project.retention() is not None


def test_an_outage_elsewhere_does_not_leave_the_backups_for_ever(project: Project) -> None:
    project.setup()
    project.took_snapshots()
    result = project.teardown(UNREACHABLE="far-1-a")
    assert result.returncode == 1   # the other disks could not be listed
    assert "Disk osce-marker is deleted" in result.stdout
    assert project.snapshots() == ["by-hand"]
    again = project.teardown()
    assert again.returncode == 0, again.stderr
    assert project.retention() is None


def test_setup_still_finds_a_gpu_zone_while_another_region_does_not_answer(project: Project) -> None:
    result = project.setup("zones=$(zones_with nvidia-l4); echo zones=$zones", UNREACHABLE="far-1-a")
    assert result.returncode == 0, result.stderr
    assert "zones=r-1-a" in result.stdout


def test_a_vm_that_could_not_be_looked_for_is_not_called_gone(project: Project) -> None:
    project.with_vm()
    (project.root / "config").unlink()
    result = project.teardown(REFUSE="instances list")
    assert result.returncode == 1
    assert "no such VM" not in result.stdout and "No VM named" not in result.stdout
    assert "could not be looked up" in result.stdout


def test_a_project_google_refuses_to_shut_down_is_not_called_shut_down(project: Project) -> None:
    refused = project.teardown("--delete-project", REFUSE="projects delete")
    assert refused.returncode == 1
    assert "is shut down" not in refused.stdout
    assert project.teardown("--delete-project").returncode == 0
