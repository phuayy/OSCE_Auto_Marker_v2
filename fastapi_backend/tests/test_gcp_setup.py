"""deploy/gcp/setup.sh: GPU quota accounting and the install wait.

The script is sourced with OSCE_SETUP_SOURCE_ONLY=1 (which defines its functions without running
``main``) against a fake ``gcloud`` on PATH that answers from environment variables, so the
scenarios drive the same functions the real run does.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "deploy" / "gcp" / "setup.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="bash is required")

# Answers the handful of gcloud calls these functions make. Quotas and the VM come from the
# environment; the install guest attribute from a file the test writes.
FAKE_GCLOUD = r"""#!/bin/bash
args="$*"
# Like the real gcloud, a describe command refuses --filter outright.
if [[ "$args" == *" describe "* && "$args" == *"--filter"* ]]; then
  echo "ERROR: unrecognized arguments: --filter" >&2; exit 2
fi
case "$args" in
  *"regions describe"*"quotas"*)
    printf 'CPUS\t24\t8\n'
    [[ -n "${L4_LIMIT:-}" ]] && printf 'NVIDIA_L4_GPUS\t%s\t%s\n' "$L4_LIMIT" "$L4_USAGE"
    [[ -n "${T4_LIMIT:-}" ]] && printf 'NVIDIA_T4_GPUS\t%s\t%s\n' "$T4_LIMIT" "$T4_USAGE"
    exit 0 ;;
  *"regions describe"*) exit 0 ;;
  *"project-info describe"*)
    printf 'SNAPSHOTS\t5000\t0\n'
    [[ -n "${ALL_LIMIT:-}" ]] && printf 'GPUS_ALL_REGIONS\t%s\t%s\n' "$ALL_LIMIT" "$ALL_USAGE"
    exit 0 ;;
  *"accelerator-types list"*"nvidia-l4"*) echo "$ZONE" ;;
  *"accelerator-types list"*"nvidia-tesla-t4"*) echo "$ZONE" ;;
  *"instances describe"*"guestAccelerators"*) [[ -n "${VM_ACCEL:-}" ]] && printf '%s\t1\n' "$VM_ACCEL"; exit 0 ;;
  *"instances describe"*"value(status)"*) [[ -n "${VM_STATUS:-}" ]] || exit 1; echo "$VM_STATUS" ;;
  *"instances describe"*) [[ -n "${VM_STATUS:-}" ]] || exit 1 ;;
  *"get-guest-attributes"*) cat "$SANDBOX/install_value" 2>/dev/null || true ;;
esac
exit 0
"""

# Counts the waits and kills the script on the third: a loop that never sees its report is "stuck".
FAKE_SLEEP = r"""#!/bin/bash
echo x >>"$SANDBOX/sleeps"
[[ "$(wc -l <"$SANDBOX/sleeps")" -ge 3 ]] && kill -9 "$PPID"
exit 0
"""


@pytest.fixture()
def sandbox(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("gcloud", FAKE_GCLOUD), ("sleep", FAKE_SLEEP)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)

    def run(body: str, **env: str) -> subprocess.CompletedProcess[str]:
        driver = tmp_path / "driver.sh"
        driver.write_text(
            textwrap.dedent(
                f"""\
                export SANDBOX="{tmp_path}" OSCE_SETUP_SOURCE_ONLY=1 PATH="$(cd "{bin_dir}" && pwd):$PATH"
                source "{SCRIPT}"
                PROJECT=p REGION=r-1 ZONE=r-1-a INSTANCE=osce
                OSCE_L4_PROFILE=g2-standard-8+nvidia-l4; OSCE_T4_PROFILE=n1-standard-8+nvidia-tesla-t4
                """
            )
            + textwrap.dedent(body)
        )
        merged = {
            "L4_LIMIT": "1", "L4_USAGE": "0", "T4_LIMIT": "0", "T4_USAGE": "0",
            "ALL_LIMIT": "1", "ALL_USAGE": "0", "ZONE": "r-1-a",
            **os.environ, **env,
        }
        return subprocess.run([BASH, str(driver)], capture_output=True, text=True, timeout=60, env=merged)

    run.root = tmp_path  # type: ignore[attr-defined]
    return run


# --- M42: a re-run must not count the VM's own GPU as taken ---------------------


def test_running_vm_holding_the_only_l4_keeps_the_l4_profile(sandbox) -> None:
    result = sandbox(
        "choose_region_and_gpu >/dev/null; echo \"profiles=$MACHINE_PROFILES\"",
        L4_USAGE="1", ALL_USAGE="1", VM_STATUS="RUNNING", VM_ACCEL="nvidia-l4",
    )
    assert result.returncode == 0, result.stderr
    assert "profiles=g2-standard-8+nvidia-l4" in result.stdout


def test_gpu_quota_for_a_stopped_vm_is_limit_minus_usage(sandbox) -> None:
    result = sandbox(
        "echo \"l4=$(gpu_quota NVIDIA_L4_GPUS nvidia-l4) all=$(global_gpu_quota)\"",
        L4_LIMIT="2", L4_USAGE="1", ALL_USAGE="1", VM_STATUS="TERMINATED", VM_ACCEL="nvidia-l4",
    )
    assert "l4=1 all=0" in result.stdout


def test_gpu_quota_with_no_vm_is_limit_minus_usage(sandbox) -> None:
    result = sandbox("echo \"l4=$(gpu_quota NVIDIA_L4_GPUS nvidia-l4)\"", L4_LIMIT="1", L4_USAGE="1")
    assert "l4=0" in result.stdout


def test_another_vms_usage_is_still_excluded(sandbox) -> None:
    # Two L4s in use, ours holds one of them: the other VM's one stays taken.
    result = sandbox(
        "echo \"l4=$(gpu_quota NVIDIA_L4_GPUS nvidia-l4) all=$(global_gpu_quota)\"",
        L4_LIMIT="2", L4_USAGE="2", ALL_LIMIT="2", ALL_USAGE="2", VM_STATUS="RUNNING", VM_ACCEL="nvidia-l4",
    )
    assert "l4=1 all=1" in result.stdout


def test_a_vms_other_accelerator_is_not_credited_to_this_metric(sandbox) -> None:
    result = sandbox(
        "echo \"l4=$(gpu_quota NVIDIA_L4_GPUS nvidia-l4) t4=$(gpu_quota NVIDIA_T4_GPUS nvidia-tesla-t4)\"",
        L4_LIMIT="1", L4_USAGE="0", T4_LIMIT="1", T4_USAGE="1", VM_STATUS="RUNNING", VM_ACCEL="nvidia-tesla-t4",
    )
    assert "l4=1 t4=1" in result.stdout


# --- M43: a report that lands before the wait starts is still seen --------------

WAIT = """
    VM_STARTED=1
    INSTALL_SINCE=$(( $(date +%s) - 120 ))   # taken just before the VM was started
    wait_for_install
"""


def _report(sandbox, text: str, age_seconds: int) -> None:
    (sandbox.root / "install_value").write_text(f"{text} {int(time.time()) - age_seconds}\n")


def test_a_done_report_from_before_the_wait_began_is_seen(sandbox) -> None:
    _report(sandbox, "done g2-standard-8", 60)   # after the trigger (120 s ago), before the wait
    result = sandbox(WAIT)
    assert result.returncode == 0, result.stderr
    assert "Installed" in result.stdout


def test_a_report_from_a_previous_run_is_ignored(sandbox) -> None:
    _report(sandbox, "done g2-standard-8", 3600)
    result = sandbox(WAIT)
    assert result.returncode != 0
    assert "Installed" not in result.stdout
    assert len((sandbox.root / "sleeps").read_text().splitlines()) >= 3, "kept waiting for this run's report"


def test_a_failed_report_before_the_wait_is_reported_promptly(sandbox) -> None:
    _report(sandbox, "failed python-dependencies", 60)
    result = sandbox(WAIT)
    assert result.returncode == 1
    assert "failed at step 'python-dependencies'" in result.stderr
    assert not (sandbox.root / "sleeps").exists(), "no waiting"


def test_the_trigger_time_is_taken_before_each_way_of_starting_the_vm() -> None:
    script = SCRIPT.read_text()
    body = script[script.index("ensure_vm() {"):]
    body = body[: body.index("\n}\n")]
    mark = 'INSTALL_SINCE="$(date +%s)"'
    assert body.count(mark) == 2
    assert body.index(mark) < body.index("instances stop")
    assert body.rindex(mark) < body.index("    create_vm")


def test_gpu_zone_filter_matches_the_zone_url_not_its_start() -> None:
    # gcloud filters `zone` as its full URL (https://…/zones/<zone>): a pattern
    # anchored with ^ on the zone name matches nothing, and setup then claimed
    # a region with L4s and T4s had none.
    script = SCRIPT.read_text()
    body = script[script.index("zones_with() {"):]
    body = body[: body.index("\n}\n")]
    assert 'zone~/zones/$REGION-' in body
    assert "zone~^" not in body


def test_a_quota_metric_the_region_lacks_reads_as_none(sandbox) -> None:
    # The quota calls list every metric and pick one out (`describe` refuses
    # --filter, which used to stop setup with "an unexpected error").
    result = sandbox(
        "echo \"t4=[$(gpu_quota NVIDIA_T4_GPUS nvidia-tesla-t4)] all=$(global_gpu_quota)\"",
        T4_LIMIT="", ALL_LIMIT="",
    )
    assert result.returncode == 0, result.stderr
    assert "t4=[] all=1" in result.stdout


def test_no_gate_skips_the_sign_in_client_and_the_start_page(tmp_path) -> None:
    # main() with every step stubbed: --no-gate must not ask for the client ID
    # (which loops until one is pasted) nor deploy the gate.
    calls = tmp_path / "calls"
    stubs = " ".join(
        f'{name}() {{ echo {name} >>"{calls}"; }};'
        for name in (
            "require_gcloud", "choose_project", "ensure_billing", "enable_apis", "config_load",
            "choose_region_and_gpu", "choose_settings", "config_save", "ensure_buckets",
            "ensure_secrets", "ensure_identities", "ensure_network", "upload_bundle", "ensure_vm",
            "ensure_oauth_client", "deploy_gate", "wait_for_install", "check_app", "summary",
        )
    )
    driver = tmp_path / "driver.sh"
    driver.write_text(
        f'export OSCE_SETUP_SOURCE_ONLY=1\nsource "{SCRIPT}" --no-gate\n{stubs}\nPROJECT=p\nmain\n'
    )
    result = subprocess.run([BASH, str(driver)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    ran = calls.read_text().split()
    assert "ensure_oauth_client" not in ran and "deploy_gate" not in ran
    assert ran[-1] == "summary" and "ensure_vm" in ran


# --- --cohere: the optional engine survives every later run -------------------


def _engine_flags(tmp_path: Path, args: str, saved: str) -> list[str]:
    driver = tmp_path / "engine.sh"
    driver.write_text(
        textwrap.dedent(
            f"""\
            export OSCE_SETUP_SOURCE_ONLY=1
            source "{SCRIPT}" {args}
            ok() {{ :; }}
            ENGINES="{saved}"
            apply_engine_flags
            BUNDLE_URI=gs://b/x.tar.gz ADMIN_EMAIL=a@b OSCE_SECRET_ADMIN=s DATABASE=postgres IDLE_MINUTES=30
            secret_exists() {{ return 1; }}; app_domain() {{ echo d; }}
            echo "engines=[$ENGINES]"
            vm_metadata; echo
            config_render | grep '^ENGINES='
            """
        )
    )
    result = subprocess.run([BASH, str(driver)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


@pytest.mark.parametrize(
    ("args", "saved", "expected"),
    [
        ("--cohere", "", "cohere-transcribe"),
        ("--no-cohere", "cohere-transcribe", ""),
        ("--update", "cohere-transcribe", "cohere-transcribe"),  # no flag: the saved choice is kept
        ("", "", ""),
    ],
)
def test_cohere_flag_reaches_the_vm_metadata_and_the_saved_settings(tmp_path, args, saved, expected) -> None:
    lines = _engine_flags(tmp_path, args, saved)
    assert lines[0] == f"engines=[{expected}]"
    assert lines[1].endswith(f",osce-engines={expected}")
    assert lines[2] == f"ENGINES={expected}"


def test_update_saves_the_settings_so_a_flag_given_with_update_is_remembered() -> None:
    script = SCRIPT.read_text()
    update = script[script.index('if [[ "$UPDATE_ONLY" == 1 ]]; then'):script.index('ok "Updated."')]
    assert update.index("config_save") < update.index("ensure_vm")
    main = script[script.index("main() {"):]
    assert main.index("apply_engine_flags") < main.index('if [[ "$UPDATE_ONLY" == 1 ]]; then')
