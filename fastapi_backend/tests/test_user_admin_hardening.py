"""Account-administration hardening: mail kept off the response path, reset requests that cannot void an invitation,
and a bootstrap password held to the password policy."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.security import hash_action_token
from app.domain.users import ActionTokenPurpose
from app.mail.base import EmailDeliveryError
from app.services.container import create_container
from tests.fixtures.mail import RecordingEmailSender
from tests.test_routes import build_test_client
from tests.test_user_admin import GOOD_PASSWORD, MARKER_EMAIL, _accept, _activate_marker, _headers, _invite, _mailer, _token


class GatedEmailSender(RecordingEmailSender):
    """A relay that does not answer until the test lets it."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.attempts = 0
        self.error = ""

    async def send(self, message) -> None:  # noqa: ANN001
        self.attempts += 1
        await self.gate.wait()
        if self.error:
            raise EmailDeliveryError(self.error)
        await super().send(message)


def _swap_mailer(client, mailer) -> None:
    container = client.app.state.container
    container.mailer = mailer
    container.user_admin.mailer = mailer


# --- M23: the fresh token never waits on mail ------------------------------------


def test_change_own_password_answers_before_the_notice_is_delivered(tmp_path) -> None:
    client = build_test_client(tmp_path)
    admin_token = _token(client)
    _activate_marker(client, admin_token)
    other_tab = _token(client, MARKER_EMAIL, GOOD_PASSWORD)
    mailer = GatedEmailSender()
    _swap_mailer(client, mailer)
    service = client.app.state.container.user_admin
    marker = asyncio.run(service.repository.find_by_login(MARKER_EMAIL))

    async def scenario():
        result = await asyncio.wait_for(
            service.change_own_password(marker.id, current_password=GOOD_PASSWORD, new_password="brand-new-password-1"),
            timeout=5,
        )
        assert result["token"]
        assert mailer.sent == []
        mailer.gate.set()
        await service.drain()
        return result

    asyncio.run(scenario())
    assert mailer.last.to == MARKER_EMAIL and "changed" in mailer.last.subject
    # Other sessions are still revoked.
    assert client.get("/api/sessions", headers=_headers(other_tab)).status_code == 401


def test_a_failing_relay_does_not_fail_the_password_change(tmp_path, caplog) -> None:
    client = build_test_client(tmp_path)
    _activate_marker(client, _token(client))
    mailer = GatedEmailSender()
    mailer.error = "relay down"
    mailer.gate.set()
    _swap_mailer(client, mailer)
    service = client.app.state.container.user_admin
    marker = asyncio.run(service.repository.find_by_login(MARKER_EMAIL))

    async def scenario():
        with caplog.at_level(logging.WARNING):
            result = await service.change_own_password(
                marker.id, current_password=GOOD_PASSWORD, new_password="brand-new-password-1"
            )
            await service.drain()
        return result

    assert asyncio.run(scenario())["token"]
    assert "relay down" in caplog.text


# --- M24: a reset request does the same visible work for every identifier ---------


def test_reset_request_never_waits_on_mail_for_a_known_or_unknown_identifier(tmp_path) -> None:
    client = build_test_client(tmp_path)
    _activate_marker(client, _token(client))
    mailer = GatedEmailSender()
    _swap_mailer(client, mailer)
    service = client.app.state.container.user_admin

    async def scenario():
        for identifier in ("nobody@example.edu", MARKER_EMAIL):
            await asyncio.wait_for(service.request_password_reset(identifier), timeout=5)
        assert mailer.sent == []
        mailer.gate.set()
        await service.drain()

    asyncio.run(scenario())
    assert [m.to for m in mailer.sent] == [MARKER_EMAIL]
    assert mailer.last_link().startswith("http://localhost:5173/#/reset-password/")


async def _post_until_answered(app, path: str, body: dict) -> tuple[int, bytes, asyncio.Task]:
    """Drive one ASGI request and return once its last body byte is sent, with
    the app call still running: what the client sees, not when the app is done."""
    raw = json.dumps(body).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(raw)).encode()),
        ],
        "client": ("203.0.113.9", 5000),
        "server": ("testserver", 80),
    }
    request_read = False
    never = asyncio.Event()
    answered = asyncio.Event()
    status: list[int] = []
    chunks: list[bytes] = []

    async def receive():
        nonlocal request_read
        if not request_read:
            request_read = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await never.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            status.append(message["status"])
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                answered.set()

    call = asyncio.create_task(app(scope, receive, send))
    await asyncio.wait_for(answered.wait(), timeout=5)
    return status[0], b"".join(chunks), call


def test_the_reset_answer_leaves_before_anything_about_the_identifier_is_done(tmp_path) -> None:
    """L1: nothing that depends on the identifier (the lookup, the token, the
    mail) may run before the answer is sent, or its cost is a timing oracle for
    which addresses have accounts. With the account store and the relay both
    held shut, the answer still goes out, the same for a known and an unknown address."""
    client = build_test_client(tmp_path)
    _activate_marker(client, _token(client))
    mailer = GatedEmailSender()
    _swap_mailer(client, mailer)
    service = client.app.state.container.user_admin
    store_open = asyncio.Event()
    looked_up: list[str] = []
    find_by_login = service.repository.find_by_login

    async def held_lookup(identifier):
        await store_open.wait()
        looked_up.append(identifier)
        return await find_by_login(identifier)

    service.repository.find_by_login = held_lookup

    async def scenario():
        answers, calls = [], []
        for identifier in (MARKER_EMAIL, "nobody@example.edu"):
            status, body, call = await _post_until_answered(
                client.app, "/api/auth/password-reset/request", {"identifier": identifier}
            )
            answers.append((status, json.loads(body)))
            calls.append(call)
        looked_up_before_answering = list(looked_up)
        store_open.set()
        mailer.gate.set()
        await asyncio.gather(*calls)
        await service.drain()
        return answers, looked_up_before_answering

    (known, unknown), looked_up_before_answering = asyncio.run(scenario())
    assert known[0] == unknown[0] == 200 and known[1] == unknown[1]
    assert looked_up_before_answering == [], "the answer waited on the account lookup"
    assert [m.to for m in mailer.sent] == [MARKER_EMAIL]


def test_a_reset_mail_failure_is_logged_not_raised(tmp_path, caplog) -> None:
    client = build_test_client(tmp_path)
    _activate_marker(client, _token(client))
    mailer = GatedEmailSender()
    mailer.error = "relay down"
    mailer.gate.set()
    _swap_mailer(client, mailer)
    service = client.app.state.container.user_admin

    async def scenario():
        with caplog.at_level(logging.WARNING):
            await service.request_password_reset(MARKER_EMAIL)
            await service.drain()

    asyncio.run(scenario())
    assert "relay down" in caplog.text


def test_the_reset_endpoint_still_answers_identically_and_throttles(tmp_path) -> None:
    client = build_test_client(tmp_path)
    _activate_marker(client, _token(client))
    known = client.post("/api/auth/password-reset/request", json={"identifier": MARKER_EMAIL})
    unknown = client.post("/api/auth/password-reset/request", json={"identifier": "nobody@example.edu"})
    assert known.status_code == unknown.status_code == 200 and known.json() == unknown.json()
    limit = client.app.state.container.settings.token_rate_limit_max_attempts
    statuses = [
        client.post("/api/auth/password-reset/request", json={"identifier": "x@example.edu"}).status_code
        for _ in range(limit)
    ]
    assert statuses[-1] == 429


# --- M25: a reset request cannot void someone's invitation -----------------------


def test_a_reset_request_for_an_invited_account_leaves_the_invitation_alone(tmp_path) -> None:
    client = build_test_client(tmp_path)
    mailer = _mailer(client)
    _invite(client, _token(client))
    invite_token = mailer.last_token()
    sent = len(mailer.sent)
    service = client.app.state.container.user_admin

    async def request_and_settle():
        await service.request_password_reset(MARKER_EMAIL)
        await service.drain()

    asyncio.run(request_and_settle())

    assert len(mailer.sent) == sent
    token_hash = hash_action_token(invite_token)
    pending = asyncio.run(service.repository.pending_token(
        asyncio.run(service.repository.find_by_login(MARKER_EMAIL)).id, ActionTokenPurpose.INVITE
    ))
    assert pending is not None and pending.token_hash == token_hash
    assert _accept(client, invite_token).status_code == 200


def test_a_new_reset_request_voids_only_the_earlier_reset_link(tmp_path) -> None:
    client = build_test_client(tmp_path)
    mailer = _mailer(client)
    _activate_marker(client, _token(client))
    service = client.app.state.container.user_admin

    async def request_twice() -> list[str]:
        links = []
        for _ in range(2):
            await service.request_password_reset(MARKER_EMAIL)
            await service.drain()
            links.append(mailer.last_token())
        return links

    first, second = asyncio.run(request_twice())
    assert first != second
    assert client.post("/api/auth/password-reset/describe", json={"token": first}).json()["reason"] == "used"
    assert client.post("/api/auth/password-reset/describe", json={"token": second}).json()["valid"] is True


def test_resending_an_invite_still_voids_the_previous_invite(tmp_path) -> None:
    client = build_test_client(tmp_path)
    mailer = _mailer(client)
    admin_token = _token(client)
    created = _invite(client, admin_token)
    first = mailer.last_token()
    assert client.post(f"/api/admin/users/{created.json()['user']['id']}/resend-invite", headers=_headers(admin_token)).status_code == 200
    assert client.post("/api/auth/invitations/describe", json={"token": first}).json()["valid"] is False
    assert client.post("/api/auth/invitations/describe", json={"token": mailer.last_token()}).json()["valid"] is True


def test_an_issued_reset_token_does_not_void_a_live_invite_at_the_repository(tmp_path) -> None:
    client = build_test_client(tmp_path)
    repository = client.app.state.container.users
    _invite(client, _token(client))
    user = asyncio.run(repository.find_by_login(MARKER_EMAIL))
    from datetime import timedelta
    from app.database.models import utc_now

    asyncio.run(
        repository.issue_token(
            user_id=user.id,
            purpose=ActionTokenPurpose.PASSWORD_RESET,
            token_hash="x" * 64,
            expires_at=utc_now() + timedelta(minutes=5),
        )
    )
    assert asyncio.run(repository.pending_token(user.id, ActionTokenPurpose.INVITE)) is not None


# --- M44: the bootstrap password is held to the policy ---------------------------


def _bootstrap(tmp_path: Path, password: str, *, environment: str):
    settings = Settings(
        root_dir=tmp_path,
        backend_root=tmp_path,
        auth_bcrypt_rounds=4,
        default_admin_password=password,
        environment=environment,
        app_database_url="",
        database_url="",
    )
    container = create_container(settings, mailer=RecordingEmailSender())
    asyncio.run(container.artifacts.ensure_storage_layout())
    asyncio.run(container.auth.initialize())
    return container, lambda: asyncio.run(container.user_admin.ensure_bootstrap_admin())


@pytest.mark.parametrize("password", ["change-me", "<generate: a strong first-boot password>", "admin", "ChangeMe-1234567", "Password-12345", "choose-a-login-password"])
def test_production_refuses_a_placeholder_or_weak_bootstrap_password(tmp_path, password) -> None:
    container, bootstrap = _bootstrap(tmp_path, password, environment="production")
    with pytest.raises(RuntimeError, match="DEFAULT_ADMIN_PASSWORD"):
        bootstrap()
    assert asyncio.run(container.users.count()) == 0


@pytest.mark.parametrize("password", ["Correct-Horse-Password-7", "my-secret-admin-phrase-91", "xK9!changeMEnot-really"])
def test_a_strong_password_containing_a_placeholder_word_is_accepted(password) -> None:
    from app.domain.users import bootstrap_password_problems

    assert bootstrap_password_problems(password, username="admin") == []


def test_development_warns_and_still_seeds_the_admin(tmp_path, caplog) -> None:
    container, bootstrap = _bootstrap(tmp_path, "change-me", environment="development")
    with caplog.at_level(logging.WARNING):
        outcome = bootstrap()
    assert outcome.action == "created"
    assert "DEFAULT_ADMIN_PASSWORD" in caplog.text


def test_a_strong_bootstrap_password_is_fine_in_production(tmp_path, caplog) -> None:
    container, bootstrap = _bootstrap(tmp_path, "k7Vq-2mXw9-Zt4Rb-pL8s", environment="production")
    with caplog.at_level(logging.WARNING):
        assert bootstrap().action == "created"
    assert "DEFAULT_ADMIN_PASSWORD" not in caplog.text


def test_existing_accounts_skip_the_bootstrap_password_check(tmp_path) -> None:
    container, bootstrap = _bootstrap(tmp_path, "k7Vq-2mXw9-Zt4Rb-pL8s", environment="production")
    bootstrap()
    container.user_admin.settings = replace(container.settings, default_admin_password="change-me")
    assert bootstrap().action == "existing"
