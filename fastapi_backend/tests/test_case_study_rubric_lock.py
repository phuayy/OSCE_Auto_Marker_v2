"""One rubric extraction wins for every process, whatever happens to the lock.

Real processes, because the lock is the operating system's: what matters is
what it does when its holder is killed, slow, or on a machine whose clock is
wrong. Each process extracts a list of a different length, so two that marked
against different criteria are visible as different labels.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import case_study_rubric  # noqa: E402
import rubric_llm_fallback  # noqa: E402

NO_CHECKLIST = "[Page 1]\n" + "A patient asks the pharmacist for advice about a rash. " * 8

MARKER = """
import json, sys, time
from pathlib import Path
scripts, case, cache, count, seconds = sys.argv[1:]
sys.path.insert(0, scripts)
import case_study_rubric, rubric_llm_fallback

def extract(kind, text, *, router=None):
    print("extracting", flush=True)
    time.sleep(float(seconds))
    criteria = [{"label": f"Criterion {i}", "is_critical": False} for i in range(int(count))]
    return rubric_llm_fallback.LlmRubricExtraction(kind, {"criteria": criteria}, model="m", provider="p")

rubric_llm_fallback.extract_rubric_with_llm = extract
rubric = case_study_rubric.load_case_study_rubric(Path(case), cache_dir=Path(cache))
print(json.dumps([item["label"] for item in rubric.criteria]))
"""


class Panel:
    def __init__(self, tmp_path: Path) -> None:
        self.case = tmp_path / "case.txt"
        self.case.write_text(NO_CHECKLIST, encoding="utf-8")
        self.cache = tmp_path / "cache"
        self.entry = case_study_rubric.entry_path(self.cache, case_study_rubric.file_digest(self.case))
        self.lock = self.entry.with_suffix(".lock")
        self.processes: list[subprocess.Popen[str]] = []

    def start(self, *, count: int, seconds: float, **env: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [sys.executable, "-c", MARKER, str(SCRIPTS), str(self.case), str(self.cache), str(count), str(seconds)],
            env={**os.environ, "RUBRIC_LLM_FALLBACK": "true", **env},
            stdout=subprocess.PIPE,
            text=True,
        )
        self.processes.append(process)
        return process

    def start_holder(self, **kwargs) -> subprocess.Popen[str]:
        holder = self.start(**kwargs)
        assert holder.stdout is not None and holder.stdout.readline().strip() == "extracting"
        return holder


@pytest.fixture()
def panel(tmp_path: Path):
    built = Panel(tmp_path)
    yield built
    for process in built.processes:
        process.kill()
        process.communicate()


def finish(*processes: subprocess.Popen[str]) -> tuple[int, list[list[str]]]:
    """``(extractions these processes ran, the labels each one returned)``."""
    outputs = [process.communicate(timeout=40)[0].split("\n") for process in processes]
    assert [process.returncode for process in processes] == [0] * len(processes)
    return sum(out.count("extracting") for out in outputs), [json.loads(out[-2]) for out in outputs]


def test_waiters_take_over_one_at_a_time_when_the_holder_is_killed(panel: Panel) -> None:
    holder = panel.start_holder(count=5, seconds=60)
    waiters = [panel.start(count=count, seconds=0.5) for count in (2, 3, 4)]
    time.sleep(2)
    holder.kill()

    extractions, labels = finish(*waiters)

    assert extractions == 1
    assert labels[0] == labels[1] == labels[2]


def test_a_waiter_that_outlasts_its_wait_still_agrees_with_the_holder(panel: Panel) -> None:
    """The wait is bounded, so a stuck holder cannot stop a run; the first
    result published is then everybody's, the late holder's included."""
    holder = panel.start_holder(count=4, seconds=6)
    waiter = panel.start(count=2, seconds=0, LLM_TOTAL_TIMEOUT_SECONDS="0.2")

    _extractions, labels = finish(waiter, holder)

    assert labels == [["Criterion 0", "Criterion 1"]] * 2


@pytest.mark.parametrize("skew", [-3600, 3600])
def test_a_clock_difference_neither_steals_nor_prolongs_the_lock(panel: Panel, skew: int) -> None:
    holder = panel.start_holder(count=4, seconds=3)
    waiter = panel.start(count=2, seconds=0)
    while holder.poll() is None:
        try:
            os.utime(panel.lock, (time.time() + skew,) * 2)
        except OSError:
            pass
        time.sleep(0.02)

    extractions, labels = finish(holder, waiter)

    assert extractions == 0  # the holder's own line was already read
    assert labels[0] == labels[1]


def test_a_lock_file_left_behind_never_delays_a_run(panel: Panel) -> None:
    panel.cache.mkdir()
    panel.lock.write_text("", encoding="utf-8")
    started = time.monotonic()

    finish(panel.start(count=2, seconds=0))

    assert time.monotonic() - started < 20


def test_a_lock_that_cannot_be_opened_still_yields_one_rubric(panel: Panel) -> None:
    panel.lock.mkdir(parents=True)
    first = panel.start_holder(count=4, seconds=3)
    second = panel.start(count=2, seconds=0)

    _extractions, labels = finish(second, first)

    assert labels[0] == labels[1]


def test_an_unusable_cache_folder_falls_back_to_extracting(panel: Panel) -> None:
    panel.cache.write_text("a file where the folder should be", encoding="utf-8")

    extractions, labels = finish(panel.start(count=2, seconds=0), panel.start(count=2, seconds=0))

    assert extractions == 2
    assert labels[0] == labels[1]


def test_an_entry_another_process_is_reading_is_still_replaced(panel: Panel) -> None:
    """Windows refuses to replace a file someone has open. A retired entry is
    polled by every waiter, and losing the publish let each extract its own."""
    panel.cache.mkdir()
    panel.entry.write_text("{}", encoding="utf-8")
    reader = panel.entry.open(encoding="utf-8")
    marker = panel.start_holder(count=3, seconds=0)
    threading.Timer(0.2, reader.close).start()

    _extractions, labels = finish(marker)

    assert [item["label"] for item in json.loads(panel.entry.read_text(encoding="utf-8"))["criteria"]] == labels[0]


def test_an_entry_held_open_for_seconds_is_waited_out(panel: Panel) -> None:
    """A backup or virus scanner can hold it that long; giving up let the next
    marker extract a list of its own."""
    panel.cache.mkdir()
    panel.entry.write_text("{}", encoding="utf-8")
    reader = panel.entry.open(encoding="utf-8")
    first = panel.start_holder(count=4, seconds=0)
    second = panel.start(count=2, seconds=0)
    threading.Timer(3, reader.close).start()

    extractions, labels = finish(second, first)

    assert extractions == 0  # the first one's own line was already read
    assert labels[0] == labels[1]


def test_an_entry_that_cannot_be_stored_is_reported(tmp_path: Path, monkeypatch, capsys) -> None:
    case = tmp_path / "case.txt"
    case.write_text(NO_CHECKLIST + "\nAnalytical Checklist\n1. Greets the patient.\n2. Asks why.\n", encoding="utf-8")

    def refuse(*_args, **_kwargs):
        raise PermissionError("in use")

    monkeypatch.setattr(case_study_rubric, "atomic_replace", refuse)
    rubric = case_study_rubric.load_case_study_rubric(case, cache_dir=tmp_path / "cache")

    assert len(rubric.criteria) == 2
    assert "could not be stored" in capsys.readouterr().err
    assert not list((tmp_path / "cache").glob("*.tmp"))


def test_an_entry_that_is_not_text_is_ignored(panel: Panel) -> None:
    panel.cache.mkdir()
    panel.entry.write_bytes(b"\xff\xfe\x00garbage")

    extractions, _labels = finish(panel.start(count=2, seconds=0))

    assert extractions == 1


def test_the_wait_covers_every_call_an_extraction_may_make(monkeypatch) -> None:
    monkeypatch.delenv("LLM_TOTAL_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("LLM_REQUEST_TIMEOUT_SECONDS", "360")
    calls = rubric_llm_fallback.MAX_REPAIR_PASSES + 1
    assert rubric_llm_fallback.extraction_budget_seconds() == calls * 900
    monkeypatch.setenv("LLM_TOTAL_TIMEOUT_SECONDS", "2000")
    assert rubric_llm_fallback.extraction_budget_seconds() == calls * 2000
