"""Resolving an operator-supplied host must not freeze the event loop.

The SSRF guards resolve a webhook's or a custom provider's host and judge every
address it answers with. ``getaddrinfo`` blocks for as long as the system
resolver takes (seconds when a DNS server is slow or unreachable), and the API
process is one event loop: a lookup made inline in a coroutine stalls every
HTTP request, the change feed and the job heartbeats of the process, the
failure CLAUDE.md rules out for transcript post-processing.

DNS is faked at ``socket.getaddrinfo``, the real boundary. Each lookup records
whether it ran on a thread that is running an event loop, the one thread a
blocking lookup freezes. Where the test owns the loop, a lookup also waits for
a coroutine on that loop to run before it answers, so a stall is observed
directly rather than timed.
"""

from __future__ import annotations

import asyncio
import socket
import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

from app.core.config import Settings
from app.database.orm import OrmDatabase
from app.repositories.custom_provider_repository import CustomProviderRepository
from app.repositories.webhook_repository import WebhookRepository
from app.services.custom_provider_service import CustomProviderService
from app.services.webhook_dispatcher import WebhookDispatcher

WEBHOOK_HOST = "hooks.example.test"
GATEWAY_HOST = "gateway.example.test"
PUBLIC_ADDRESS = "93.184.216.34"  # public unicast: passes the webhook policy and the provider policy
LOOPBACK = "127.0.0.1"

# How long a lookup waits for the loop to run something before answering. A
# lookup made off the loop is answered within milliseconds; one made on it
# waits the whole time, because nothing else on that thread can run.
SLOW_RESOLVER_SECONDS = 1.0


def _on_an_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@dataclass(frozen=True)
class Lookup:
    host: str
    on_event_loop: bool
    loop_served_meanwhile: bool


class SlowDns:
    """``socket.getaddrinfo`` for the hosts in ``answers``; every other name
    goes to the real resolver. A faked lookup does not answer until
    :meth:`serve` has run on the event loop, or ``wait_seconds`` pass."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answers: dict[str, str], wait_seconds: float) -> None:
        self.answers = answers
        self.wait_seconds = wait_seconds
        self.lookups: list[Lookup] = []
        self._waiting: list[threading.Event] = []
        self._lock = threading.Lock()
        real = socket.getaddrinfo

        def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
            name = host.decode() if isinstance(host, bytes) else str(host)
            if name not in self.answers:
                return real(host, port, family, type, proto, flags)
            on_loop = _on_an_event_loop()
            served = threading.Event()
            with self._lock:
                self._waiting.append(served)
            loop_served = served.wait(self.wait_seconds)
            self.lookups.append(Lookup(name, on_loop, loop_served))
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (self.answers[name], port or 0))]

        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)

    async def serve(self) -> None:
        """Everything else the API process serves: it runs whenever the loop
        is free, and answers each lookup that is waiting."""
        while True:
            await asyncio.sleep(0.005)
            with self._lock:
                for served in self._waiting:
                    served.set()
                self._waiting.clear()

    def of(self, host: str) -> list[Lookup]:
        return [lookup for lookup in self.lookups if lookup.host == host]


async def _while_serving(dns: SlowDns, operation):
    server = asyncio.create_task(dns.serve())
    try:
        return await operation
    finally:
        server.cancel()


# ---------------------------------------------------------------------------
# Where the test owns the loop: the loop keeps serving while the host resolves
# ---------------------------------------------------------------------------


class _StubResponse:
    status_code = 200


class _StubClient:
    def __init__(self) -> None:
        self.urls: list[str] = []

    async def __aenter__(self) -> "_StubClient":
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    async def post(self, url, content=None, headers=None):
        self.urls.append(url)
        return _StubResponse()


def test_a_webhook_delivery_keeps_the_event_loop_serving_while_its_host_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit repro: every delivery attempt re-validates the URL, and that
    lookup ran inline in ``deliver``. The POST button's /test route and every
    notification fan-out go through the same call."""
    dns = SlowDns(monkeypatch, {WEBHOOK_HOST: PUBLIC_ADDRESS}, SLOW_RESOLVER_SECONDS)
    client = _StubClient()
    repository = WebhookRepository(OrmDatabase(tmp_path / "app.sqlite3"))
    settings = Settings(
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        scorer_python_bin="python",
        webhook_allow_private_urls=False,
    )
    dispatcher = WebhookDispatcher(settings, repository, client_factory=lambda: client)

    async def scenario() -> bool:
        subscription = await repository.create(url=f"https://{WEBHOOK_HOST}/hook")
        return await _while_serving(
            dns,
            dispatcher.deliver(subscription, "scoring.completed", {"id": "notif-1", "title": "Done"}),
        )

    assert asyncio.run(scenario()) is True
    assert client.urls == [f"https://{WEBHOOK_HOST}/hook"]
    lookups = dns.of(WEBHOOK_HOST)
    assert lookups, "the delivery must still resolve and judge the host"
    assert all(lookup.loop_served_meanwhile for lookup in lookups), lookups


def test_saving_a_custom_provider_keeps_the_event_loop_serving_while_its_host_resolves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dns = SlowDns(monkeypatch, {GATEWAY_HOST: PUBLIC_ADDRESS}, SLOW_RESOLVER_SECONDS)
    database = OrmDatabase(tmp_path / "providers.sqlite3")
    service = CustomProviderService(CustomProviderRepository(database))

    async def scenario():
        await database.initialize()
        return await _while_serving(
            dns,
            service.save({"id": "campus-gateway", "label": "Campus", "baseUrl": f"https://{GATEWAY_HOST}/v1"}),
        )

    spec = asyncio.run(scenario())

    assert spec.id == "campus-gateway"
    lookups = dns.of(GATEWAY_HOST)
    assert lookups, "the save must still resolve and judge the host"
    assert all(lookup.loop_served_meanwhile for lookup in lookups), lookups


def test_a_custom_provider_whose_host_resolves_to_loopback_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Moving the lookup off the loop must not move it out of the save: a
    check that is no longer awaited would accept this silently."""
    SlowDns(monkeypatch, {GATEWAY_HOST: LOOPBACK}, wait_seconds=0)
    database = OrmDatabase(tmp_path / "providers.sqlite3")
    service = CustomProviderService(CustomProviderRepository(database))

    async def scenario() -> None:
        await database.initialize()
        await service.save({"id": "campus-gateway", "label": "Campus", "baseUrl": f"https://{GATEWAY_HOST}/v1"})

    from app.llm.custom import CustomProviderError

    with pytest.raises(CustomProviderError):
        asyncio.run(scenario())

    async def stored() -> list:
        return await service.list_specs()

    assert asyncio.run(stored()) == []


# ---------------------------------------------------------------------------
# Through the HTTP API: no lookup runs on the thread serving requests
# ---------------------------------------------------------------------------


def test_registering_and_editing_a_webhook_resolve_its_host_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_routes import build_test_client
    from tests.test_webhook_routes import _authed

    client = build_test_client(tmp_path)
    headers = _authed(client)
    dns = SlowDns(monkeypatch, {WEBHOOK_HOST: PUBLIC_ADDRESS}, wait_seconds=0)

    created = client.post("/api/admin/webhooks", json={"url": f"https://{WEBHOOK_HOST}/a"}, headers=headers)
    assert created.status_code == 201, created.text
    webhook_id = created.json()["webhook"]["id"]
    edited = client.put(
        f"/api/admin/webhooks/{webhook_id}", json={"url": f"https://{WEBHOOK_HOST}/b"}, headers=headers
    )
    assert edited.status_code == 200, edited.text

    lookups = dns.of(WEBHOOK_HOST)
    assert len(lookups) >= 2, "both writes must still resolve and judge the host"
    assert [lookup for lookup in lookups if lookup.on_event_loop] == []


def test_adding_and_editing_a_custom_provider_resolve_its_host_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_custom_providers import build_client

    client = build_client(tmp_path)
    dns = SlowDns(monkeypatch, {GATEWAY_HOST: PUBLIC_ADDRESS}, wait_seconds=0)
    definition = {"id": "campus-gateway", "label": "Campus", "baseUrl": f"https://{GATEWAY_HOST}/v1"}

    created = client.post("/api/admin/settings/llm-providers", json=definition)
    assert created.status_code == 201, created.text
    edited = client.put(
        "/api/admin/settings/llm-providers/campus-gateway", json={**definition, "label": "Campus AI"}
    )
    assert edited.status_code == 200, edited.text

    lookups = dns.of(GATEWAY_HOST)
    assert len(lookups) >= 2, "both writes must still resolve and judge the host"
    assert [lookup for lookup in lookups if lookup.on_event_loop] == []


def test_the_settings_connection_test_resolves_a_custom_provider_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The connect-time guard (``GuardedTransport``) resolves inside the
    synchronous LLM request. In the API process that request is the settings
    screen's Test button, which must keep running it on a worker thread. The
    endpoint answers loopback at probe time, so the guard refuses it before
    any connection and the test needs no network."""
    from tests.test_custom_providers import build_client

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("LLM_MAX_ATTEMPTS_PER_MODE", "1")
    client = build_client(tmp_path)
    dns = SlowDns(monkeypatch, {GATEWAY_HOST: PUBLIC_ADDRESS}, wait_seconds=0)
    created = client.post(
        "/api/admin/settings/llm-providers",
        json={"id": "campus-gateway", "label": "Campus", "baseUrl": f"https://{GATEWAY_HOST}/v1", "apiKey": "sk-test-0123456789abcdef"},
    )
    assert created.status_code == 201, created.text
    saved = len(dns.of(GATEWAY_HOST))

    dns.answers[GATEWAY_HOST] = LOOPBACK
    probed = client.post(
        "/api/admin/settings/llm-providers/test", json={"providerId": "campus-gateway", "model": "some-model"}
    )

    assert probed.status_code == 200
    assert probed.json()["ok"] is False
    at_request_time = dns.of(GATEWAY_HOST)[saved:]
    assert at_request_time, "the connection must still resolve and judge the host"
    assert [lookup for lookup in at_request_time if lookup.on_event_loop] == []
