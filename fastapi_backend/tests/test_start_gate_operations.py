"""The start gate against Compute Engine itself: which URLs it asks for, when a
remembered start is over, and two starts at once.

These drive the real ``RestComputeClient`` over a stand-in for Google's API, so
they also cover what the fakes in ``test_start_gate.py`` replace.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient

GATE_DIR = Path(__file__).resolve().parents[2] / "deploy" / "gcp" / "gate"
sys.path.insert(0, str(GATE_DIR))

from osce_gate import cli  # noqa: E402
from osce_gate.auth import Allowlist  # noqa: E402
from osce_gate.compute import InstanceRef, RestComputeClient  # noqa: E402
from osce_gate.hardware import parse_profiles  # noqa: E402
from osce_gate.history import MemoryHistory  # noqa: E402
from osce_gate.main import GateConfig, create_app  # noqa: E402

ZONE_URL = "https://compute.googleapis.com/compute/v1/projects/p/zones/z"
VM_URL = f"{ZONE_URL}/instances/osce"
# The shape of a real Compute operation name.
START_OP = "operation-1792922400000-60a1b2c3d4e5f-0a1b2c3d-4e5f6a7b"
L4_THEN_T4 = parse_profiles("g2-standard-8, n1-standard-8+nvidia-tesla-t4")


def _response(status_code: int, body: dict | None = None) -> requests.Response:
    response = requests.Response()
    response.status_code = status_code
    response.json = lambda **_kw: body or {}  # type: ignore[method-assign]
    return response


class Google:
    """One VM and its operations, behind the ``get`` / ``post`` of a session.

    A change to a VM that is not stopped, or that another change still holds,
    is refused with 400, as Compute refuses it.
    """

    def __init__(self, status: str = "TERMINATED", machine_type: str = "g2-standard-8") -> None:
        self.status = status
        self.machine_type = machine_type
        self.accelerators: list[dict] = (
            [] if machine_type.startswith("g2-") else [{"acceleratorType": "x/nvidia-tesla-t4", "acceleratorCount": 1}]
        )
        self.operations: dict[str, dict] = {}
        self.urls: list[str] = []
        self.starts = 0
        self.change_seconds = 0.0
        self.changing = threading.Lock()
        self.vm_read = 200
        self.operation_answer: requests.Response | Exception | None = None   # to every read of an operation
        self.on_operation_read = lambda: None
        self.on_post = lambda url: None

    def get(self, url: str, params: dict | None = None, timeout: float = 0) -> requests.Response:
        self.urls.append(url)
        if url == VM_URL and self.vm_read != 200:
            return _response(self.vm_read)
        if url == VM_URL:
            return _response(200, {"status": self.status, "machineType": f"x/{self.machine_type}",
                                   "guestAccelerators": self.accelerators,
                                   "lastStartTimestamp": "2026-10-25T10:00:00.000-00:00"})
        if url.startswith(f"{ZONE_URL}/operations/"):
            if isinstance(self.operation_answer, Exception):
                raise self.operation_answer
            if self.operation_answer is not None:
                return self.operation_answer
            self.on_operation_read()
            body = self.operations.get(url.rsplit("/", 1)[-1])
            return _response(200, body) if body else _response(404)
        return _response(404)

    def post(self, url: str, json: dict | None = None, timeout: float = 0) -> requests.Response:
        self.urls.append(url)
        refused = self.on_post(url)
        if refused is not None:
            return refused
        if url.endswith("/wait"):
            return _response(200, self.operations[url.split("/")[-2]])
        if self.status != "TERMINATED" or not self.changing.acquire(blocking=False):
            return _response(400)
        try:
            time.sleep(self.change_seconds)
            if url.endswith("/setMachineType"):
                self.machine_type = json["machineType"].rsplit("/", 1)[-1]
            elif url.endswith("/setMachineResources"):
                self.accelerators = json["guestAccelerators"]
            else:
                assert url == f"{VM_URL}/start"
                self.starts += 1
                self.status = "PROVISIONING"
        finally:
            self.changing.release()
        name = START_OP if url.endswith("/start") else f"operation-{len(self.operations)}"
        self.operations[name] = {"status": "DONE"}
        return _response(200, {"name": name})


def _page(google: Google, *, profiles=()) -> TestClient:
    config = GateConfig(
        project="p", zone="z", instance="osce", app_url="https://marker.example.org",
        probe_url="https://marker.example.org", google_client_id="client-id",
        allowlist=Allowlist.parse("dr.m@example.org", ""), session_secret="s" * 40,
        cookie_secure=False, machine_profiles=profiles,
    )
    app = create_app(
        config,
        compute=RestComputeClient(InstanceRef("p", "z", "osce"), session=google),
        verify_token=lambda _credential: {"email": "dr.m@example.org", "email_verified": True},
        history=MemoryHistory(),
        probe=lambda _url: False,
    )
    client = TestClient(app)
    client.post("/api/session", json={"credential": "token"})
    return client


def _status(client: TestClient, operation: str = START_OP) -> dict:
    response = client.get("/api/status", params={"operation": operation})
    assert response.status_code == 200, response.text
    return response.json()


# --- the caller's operation id becomes part of a URL ----------------------------


@pytest.mark.parametrize(
    "operation",
    [
        "../../../../projects/OTHER/global/firewalls?alt=json&x=",
        "..",
        "op/../../instances/other",
        "op?alt=media",
        "op#x",
        "op%2f..",
        "op\n",
        "op\u0661",
        "a" * 200,
    ],
)
def test_a_malformed_operation_id_never_reaches_google_and_the_page_still_gets_its_status(operation: str) -> None:
    google = Google()
    body = _status(_page(google), operation)
    assert google.urls == [VM_URL]
    # Ignored, not refused: a page that remembers a bad id must not lose its status.
    assert body["stage"] == "stopped"


def test_a_real_operation_id_is_looked_up() -> None:
    google = Google()
    _status(_page(google))
    assert f"{ZONE_URL}/operations/{START_OP}" in google.urls


# --- a remembered start is over once its operation is ---------------------------


def test_a_start_counts_as_requested_until_its_operation_is_done() -> None:
    google = Google()
    client = _page(google)
    google.operations[START_OP] = {"status": "RUNNING"}
    body = _status(client)
    assert (body["stage"], body["starting"]) == ("requested", True)


def test_a_vm_that_went_off_again_after_the_start_is_stopped() -> None:
    google = Google()
    client = _page(google)
    assert client.post("/api/start").json()["operation"] == START_OP
    assert _status(client)["stage"] == "provisioning"
    google.status = "TERMINATED"
    body = _status(client)
    assert (body["stage"], body["starting"], body["error"]) == ("stopped", False, None)
    # And the same tab can start it again.
    assert client.post("/api/start").json()["started"] is True
    assert _status(client)["stage"] == "provisioning"


def test_an_operation_google_no_longer_knows_is_not_a_start() -> None:
    assert _status(_page(Google()))["stage"] == "stopped"


def test_a_failed_operation_says_why() -> None:
    google = Google()
    google.operations[START_OP] = {"status": "DONE", "error": {"errors": [{"code": "ZONE_RESOURCE_POOL_EXHAUSTED"}]}}
    body = _status(_page(google))
    assert body["stage"] == "failed" and "no GPU free" in body["error"]


def test_a_start_that_finishes_between_the_two_reads_is_not_shown_as_stopped() -> None:
    google = Google()
    google.operations[START_OP] = {"status": "RUNNING"}

    def finish() -> None:
        google.operations[START_OP] = {"status": "DONE"}
        google.status = "RUNNING"

    google.on_operation_read = finish
    assert _status(_page(google))["stage"] == "booting"


# --- two starts at once ----------------------------------------------------------


def test_two_presses_on_the_page_start_the_vm_once_and_neither_fails() -> None:
    """The VM is on yesterday's T4, so a start re-shapes it first: while it
    does, the VM still reads as stopped and Compute refuses a second change."""
    google = Google(machine_type="n1-standard-8")
    google.change_seconds = 0.1
    client = _page(google, profiles=L4_THEN_T4)
    answers: list = []

    def press() -> None:
        answers.append(client.post("/api/start"))

    threads = [threading.Thread(target=press) for _ in range(2)]
    for thread in threads:
        thread.start()
        time.sleep(0.03)
    for thread in threads:
        thread.join(20)
    assert [answer.status_code for answer in answers] == [200, 200]
    assert sorted(answer.json()["started"] for answer in answers) == [False, True]
    assert google.starts == 1


def test_people_who_press_while_a_search_runs_get_its_answer_and_a_later_press_searches_again() -> None:
    google = Google()
    searching = threading.Event()

    def sold_out(url: str) -> requests.Response | None:
        if not url.endswith("/start"):
            return None
        google.starts += 1
        searching.set()
        time.sleep(0.3)
        name = f"operation-sold-out-{google.starts}"
        google.operations[name] = {"status": "DONE", "error": {"errors": [{"code": "ZONE_RESOURCE_POOL_EXHAUSTED"}]}}
        return _response(200, {"name": name})

    google.on_post = sold_out  # type: ignore[assignment]
    client = _page(google, profiles=L4_THEN_T4)
    answers: list = []
    threads = [threading.Thread(target=lambda: answers.append(client.post("/api/start"))) for _ in range(6)]
    threads[0].start()
    assert searching.wait(5)
    for thread in threads[1:]:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert [answer.status_code for answer in answers] == [503] * 6
    assert len({answer.json()["detail"] for answer in answers}) == 1
    assert google.starts == 2   # one L4, one T4
    assert client.post("/api/start").status_code == 503
    assert google.starts == 4


def test_a_search_that_broke_is_answered_to_those_who_waited_and_does_not_block_the_next() -> None:
    google = Google()
    searching = threading.Event()

    def broken(url: str) -> requests.Response:
        google.starts += 1
        searching.set()
        time.sleep(0.3)
        return _response(500)

    google.on_post = broken  # type: ignore[assignment]
    client = _page(google, profiles=L4_THEN_T4)
    answers: list = []
    threads = [threading.Thread(target=lambda: answers.append(client.post("/api/start"))) for _ in range(3)]
    threads[0].start()
    assert searching.wait(5)
    for thread in threads[1:]:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert [answer.status_code for answer in answers] == [502] * 3
    assert google.starts == 1
    google.on_post = lambda url: None
    assert client.post("/api/start").json()["started"] is True


def test_someone_who_waited_for_a_start_also_sees_how_it_ends() -> None:
    google = Google()
    google.change_seconds = 0.3
    client = _page(google, profiles=L4_THEN_T4)
    first = threading.Thread(target=lambda: client.post("/api/start"))
    first.start()
    time.sleep(0.1)
    second = client.post("/api/start").json()
    first.join(20)
    assert (second["started"], second["operation"]) == (False, START_OP)


def _someone_else_starts_it_first(google: Google) -> None:
    def refuse(url: str) -> requests.Response:
        google.status = "PROVISIONING"
        return _response(400)

    google.on_post = refuse  # type: ignore[assignment]


@pytest.mark.parametrize("machine_type", ["g2-standard-8", "n1-standard-8"])
@pytest.mark.parametrize("profiles", [(), L4_THEN_T4])
def test_a_start_that_lost_to_one_from_elsewhere_is_not_a_failure(machine_type: str, profiles) -> None:
    google = Google(machine_type=machine_type)
    client = _page(google, profiles=profiles)
    _someone_else_starts_it_first(google)
    response = client.post("/api/start")
    assert response.status_code == 200, response.text
    assert response.json()["started"] is False
    assert response.json()["status"] == "PROVISIONING"


def test_the_terminal_start_also_says_it_is_already_starting(monkeypatch, capsys) -> None:
    google = Google()
    _someone_else_starts_it_first(google)
    monkeypatch.setattr(cli, "RestComputeClient", lambda ref: RestComputeClient(ref, session=google))
    assert cli.main(["--project", "p", "--zone", "z", "--instance", "osce"]) == 0
    assert "already PROVISIONING" in capsys.readouterr().out


@pytest.mark.parametrize("status", ["TERMINATED", "STOPPING", "REPAIRING"])
def test_a_refused_start_of_a_vm_that_is_not_coming_up_is_a_failure(status: str) -> None:
    google = Google()
    client = _page(google, profiles=L4_THEN_T4)

    def refuse(_url: str) -> requests.Response:
        google.status = status
        return _response(403)

    google.on_post = refuse  # type: ignore[assignment]
    assert client.post("/api/start").status_code == 502


def _refusal(status_code: int, reason: str = "") -> requests.Response:
    response = _response(status_code)
    response._content = f'{{"error": {{"errors": [{{"reason": "{reason}"}}]}}}}'.encode()
    return response


@pytest.mark.parametrize("answer", [_refusal(400, "invalid"), _refusal(403, "forbidden"), _response(404)])
def test_an_operation_the_gate_can_never_read_is_forgotten_and_the_page_keeps_its_status(answer: requests.Response) -> None:
    google = Google()
    client = _page(google)
    google.operation_answer = answer
    assert _status(client)["stage"] == "stopped"   # the page drops the id on this
    google.status = "RUNNING"
    assert _status(client)["stage"] == "booting"


@pytest.mark.parametrize(
    "answer", [_refusal(503), _refusal(429), _refusal(401), _refusal(403, "rateLimitExceeded"), requests.Timeout("slow"), requests.ConnectionError()]
)
def test_a_passing_error_does_not_make_the_page_forget_the_start(answer: requests.Response | Exception) -> None:
    google = Google()
    client = _page(google)
    google.operations[START_OP] = {"status": "RUNNING"}
    google.operation_answer = answer
    assert _status(client)["stage"] == "requested"   # the page keeps the id, and asks again soon
    google.status = "STAGING"
    assert _status(client)["stage"] == "provisioning"   # and still gets the VM's own state
    google.status, google.operation_answer = "TERMINATED", None
    google.operations[START_OP] = {"status": "DONE", "error": {"errors": [{"code": "ZONE_RESOURCE_POOL_EXHAUSTED"}]}}
    assert "no GPU free" in _status(client)["error"]


def _lost_wait(google: Google, *, vm_ends_up: str, reread: int = 200, answer: requests.Response | None = None) -> None:
    """Compute accepts the start, then the wait on it does not tell how it went."""

    def refuse(url: str) -> requests.Response | None:
        if not url.endswith("/wait"):
            return None
        google.status, google.vm_read = vm_ends_up, reread
        return _response(503) if answer is None else answer

    google.on_post = refuse  # type: ignore[assignment]


@pytest.mark.parametrize(
    ("vm_ends_up", "reread", "code", "says"),
    [
        ("STAGING", 200, 0, "Starting on NVIDIA L4"),
        ("TERMINATED", 200, 1, "not confirmed: the VM is TERMINATED"),
        ("TERMINATED", 503, 1, "not confirmed: the VM's state could not be read"),
    ],
)
@pytest.mark.parametrize("how", ["breaks", "gives up"])
def test_the_terminal_start_says_what_is_true_when_its_wait_does_not_tell(
    monkeypatch, capsys, vm_ends_up: str, reread: int, code: int, says: str, how: str
) -> None:
    google = Google()
    # Compute's own wait gives up after two minutes and says "still running".
    answer = _response(503) if how == "breaks" else _response(200, {"status": "RUNNING"})
    _lost_wait(google, vm_ends_up=vm_ends_up, reread=reread, answer=answer)
    monkeypatch.setattr(cli, "RestComputeClient", lambda ref: RestComputeClient(ref, session=google))
    assert cli.main(["--project", "p", "--zone", "z", "--instance", "osce"]) == code
    printed = capsys.readouterr()
    assert says in printed.out + printed.err
    # The first start may still be running: no second one beside it.
    assert google.starts == 1 and google.machine_type == "g2-standard-8"


def test_a_reshape_refused_because_someone_else_started_the_vm_is_not_a_failure() -> None:
    """The L4 is sold out; before the T4 is attached the VM is started from the console."""
    google = Google()
    client = _page(google, profiles=L4_THEN_T4)

    def hook(url: str) -> requests.Response | None:
        if url.endswith("/start"):
            google.operations["op-start"] = {"status": "DONE", "error": {"errors": [{"code": "ZONE_RESOURCE_POOL_EXHAUSTED"}]}}
            return _response(200, {"name": "op-start"})
        if url.endswith("/setMachineType"):
            google.status = "RUNNING"
            google.operations["op-type"] = {"status": "DONE", "error": {"errors": [{"code": "RESOURCE_NOT_READY"}]}}
            return _response(200, {"name": "op-type"})
        return None

    google.on_post = hook  # type: ignore[assignment]
    response = client.post("/api/start")
    assert response.status_code == 200, response.text
    assert (response.json()["started"], response.json()["status"]) == (False, "RUNNING")


def test_a_start_whose_wait_breaks_is_still_watched_to_its_failure() -> None:
    google = Google()
    client = _page(google, profiles=L4_THEN_T4)
    _lost_wait(google, vm_ends_up="TERMINATED")
    body = client.post("/api/start").json()
    assert (body["started"], body["operation"]) == (False, START_OP)
    google.status = "TERMINATED"
    google.operations[START_OP] = {"status": "DONE", "error": {"errors": [{"code": "ZONE_RESOURCE_POOL_EXHAUSTED"}]}}
    assert "no GPU free" in _status(client)["error"]
