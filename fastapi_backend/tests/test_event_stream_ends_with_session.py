"""An open event stream ends with the session that opened it.

A stream was authorised once, when it was opened, so a tab left open after a
logout, a suspension, a delete or a password change went on receiving every
change and notification, session names included. The streams here are opened
through the app, middleware and all, and read while they are still running.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

import app.services.auth_service as auth_module
from app.core.security import sign_payload, verify_signed_token
from app.domain.users import UserRole, UserStatus
from tests.test_routes import build_test_client
from tests.test_user_admin import GOOD_PASSWORD, MARKER_EMAIL, _activate_marker, _headers, _token


class _Stream:
    def __init__(self) -> None:
        self.status = 0
        self.text = ""
        self.ended = asyncio.Event()

    async def until(self, text: str) -> None:
        async with asyncio.timeout(5):
            while text not in self.text:
                assert not self.ended.is_set(), f"the stream ended; it had sent {self.text!r}"
                await asyncio.sleep(0.01)


@asynccontextmanager
async def _open(app, path: str, ticket: str):
    """One GET held open the way a browser tab holds an EventSource."""
    stream, disconnect = _Stream(), asyncio.Event()
    requested = False

    async def receive():
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            stream.status = message["status"]
        elif message["type"] == "http.response.body":
            stream.text += message.get("body", b"").decode()
            if not message.get("more_body", False):
                stream.ended.set()

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": f"ticket={ticket}".encode(), "root_path": "",
        "headers": [(b"host", b"testserver")], "client": ("203.0.113.9", 5000), "server": ("testserver", 80),
    }
    call = asyncio.create_task(app(scope, receive, send))
    try:
        yield stream
    finally:
        disconnect.set()
        await asyncio.wait_for(asyncio.gather(call, return_exceptions=True), 5)


STREAMS = ["/api/events", "/api/sessions/s1/events"]


def _run(tmp_path, path: str, scenario, *, edit_ticket=None, **settings) -> None:
    """``scenario(container, stream, announce, marker, bearer)`` over an open stream."""
    client = build_test_client(tmp_path, session_sse_enabled=True, **settings)
    marker = _activate_marker(client, _token(client))
    bearer = _token(client, MARKER_EMAIL, GOOD_PASSWORD)
    container = client.app.state.container
    ticket = client.get("/api/auth/stream-ticket", headers=_headers(bearer)).json()["ticket"]
    if edit_ticket:
        ticket = edit_ticket(container, ticket)

    async def announce(text: str) -> None:
        if path == "/api/events":
            container.changes.publish_event("notification", {"notification": {"title": text}})
        else:
            await container.events.publish("s1", "log", {"message": text})

    async def run():
        await container.sessions.write({"id": "s1", "name": "Station 3", "status": "uploaded"})
        async with _open(client.app, path, ticket) as stream:
            await stream.until("event: ready" if path == "/api/events" else "event: connected")
            await announce("before")
            await stream.until("before")
            await scenario(container, stream, announce, marker, bearer)
        async with asyncio.timeout(5):
            while container.changes.subscriber_count or container.events.get_state("s1").clients:
                await asyncio.sleep(0.01)
        await container.user_admin.drain()

    asyncio.run(run())


async def _logout(container, _marker, bearer) -> None:
    assert await container.auth.revoke_token(bearer)


async def _disable(container, marker, _bearer) -> None:
    await container.user_admin.set_status(marker["id"], UserStatus.DISABLED)


async def _delete(container, marker, _bearer) -> None:
    await container.user_admin.delete_user(marker["id"])


async def _change_password(container, marker, _bearer) -> None:
    await container.user_admin.change_own_password(
        marker["id"], current_password=GOOD_PASSWORD, new_password="brand-new-password-1"
    )


@pytest.mark.parametrize("path", STREAMS)
@pytest.mark.parametrize("end_session", [_logout, _disable, _delete, _change_password])
def test_an_open_stream_sends_nothing_after_its_session_ends(tmp_path, end_session, path) -> None:
    async def scenario(container, stream, announce, marker, bearer):
        await end_session(container, marker, bearer)
        await announce("Jane Tan is ready")
        await asyncio.sleep(0.2)
        assert "Jane Tan" not in stream.text
        await asyncio.wait_for(stream.ended.wait(), 5)

    _run(tmp_path, path, scenario)


@pytest.mark.parametrize("path", STREAMS)
def test_an_open_stream_outlives_its_ticket_and_a_role_change(tmp_path, path) -> None:
    async def scenario(container, stream, announce, marker, _bearer):
        await container.user_admin.update_user(marker["id"], role=UserRole.ADMIN)
        await asyncio.sleep(2.2)
        await announce("after")
        await stream.until("after")

    _run(tmp_path, path, scenario, stream_ticket_ttl_seconds=2)


@pytest.mark.parametrize("path", STREAMS)
@pytest.mark.parametrize("logout_first", [False, True])
def test_an_open_stream_ends_when_its_sign_in_runs_out(tmp_path, path, logout_first) -> None:
    """The logout is recorded only until the token would have expired anyway, so
    a stream quiet for that long has to be ended by the expiry itself."""

    async def scenario(container, stream, announce, _marker, bearer):
        if logout_first:
            assert await container.auth.revoke_token(bearer)
        await asyncio.sleep(3.2)
        assert await container.auth.verify_token(bearer) is None
        await announce("Jane Tan is ready")
        await asyncio.wait_for(stream.ended.wait(), 5)
        assert "Jane Tan" not in stream.text

    _run(tmp_path, path, scenario, auth_token_ttl_seconds=3)


@pytest.mark.parametrize("logout_first", [False, True])
def test_a_ticket_opens_nothing_once_its_sign_in_has_run_out(tmp_path, logout_first) -> None:
    client = build_test_client(tmp_path, auth_token_ttl_seconds=2)
    auth, bearer = client.app.state.container.auth, _token(client)
    ticket = client.get("/api/auth/stream-ticket", headers=_headers(bearer)).json()["ticket"]

    async def scenario():
        assert await auth.verify_stream_ticket(ticket)
        if logout_first:
            assert await auth.revoke_token(bearer)
        await asyncio.sleep(2.2)
        assert await auth.verify_stream_ticket(ticket) is None

    asyncio.run(scenario())


def test_a_ticket_from_before_the_sign_in_expiry_was_carried_still_streams(tmp_path) -> None:
    def as_minted_before(container, ticket):
        secret = container.auth._runtime.auth_secret
        claims = verify_signed_token(ticket, secret)
        claims.pop("parentExpiresAt", None)
        return sign_payload(claims, secret)

    async def scenario(_container, stream, announce, _marker, _bearer):
        await asyncio.sleep(3.2)
        await announce("after")
        await stream.until("after")

    _run(tmp_path, STREAMS[0], scenario, edit_ticket=as_minted_before, auth_token_ttl_seconds=3)


@pytest.mark.parametrize("path", STREAMS)
def test_a_failed_check_holds_the_event_back_and_keeps_the_stream(tmp_path, monkeypatch, path) -> None:
    monkeypatch.setattr(auth_module, "STREAM_RECHECK_SECONDS", 0.05, raising=False)

    async def scenario(container, stream, announce, _marker, _bearer):
        read_all = container.users.list_all

        async def unavailable():
            raise RuntimeError("database is restarting")

        container.users.list_all = unavailable
        container.user_directory.invalidate("test")
        await announce("during the outage")
        await asyncio.sleep(0.3)
        assert "during the outage" not in stream.text and not stream.ended.is_set()
        container.users.list_all = read_all
        await stream.until("during the outage")

    _run(tmp_path, path, scenario)


def test_an_idle_stream_ends_at_its_next_keepalive(tmp_path) -> None:
    """Nothing need happen in the app for a signed-out tab to be let go."""
    client = build_test_client(tmp_path)
    auth = client.app.state.container.auth
    bearer = _token(client)

    async def keepalives():
        try:
            while True:
                yield ": keepalive\n\n"
        finally:
            closed.append(True)

    closed: list[bool] = []

    async def scenario():
        stream = auth.guard_stream(await auth.verify_token(bearer), keepalives())
        assert await anext(stream) == ": keepalive\n\n"
        await auth.revoke_token(bearer)
        assert [frame async for frame in stream] == []

    asyncio.run(scenario())
    assert closed == [True]


def test_a_stream_opened_with_the_bearer_itself_ends_with_it(tmp_path) -> None:
    client = build_test_client(tmp_path, auth_token_ttl_seconds=2)
    auth, bearer = client.app.state.container.auth, _token(client)

    async def frames():
        yield "first"
        await asyncio.sleep(2.2)
        yield "second"

    async def scenario():
        return [frame async for frame in auth.guard_stream(await auth.verify_token(bearer), frames())]

    assert asyncio.run(scenario()) == ["first"]
