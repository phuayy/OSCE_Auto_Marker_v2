"""Emailed capabilities (invitation and password-reset tokens) never reach a
log, and never outlive a change to the account's access.

* The token travels in the JSON body of the public endpoints, never in the
  request path — the path is what uvicorn's access log (and any reverse
  proxy's) writes verbatim.
* The access-log filter redacts a token after ``/invitations/`` or
  ``/password-reset/`` anyway, for an old bundle or a hand-written request.
* Every bump of an account's ``token_version`` (a password change, a reset, a
  suspension, an activation) also voids its unused action tokens, so an
  outstanding reset link cannot undo the owner's remedy.
"""

from __future__ import annotations

import logging

from app.core.logging_utils import install_access_log_redaction
from tests.test_routes import build_test_client


TOKEN = "Qm9ndXNJbnZpdGVUb2tlbjEyMzQ1Njc4OTBhYmNkZWZnaGlqaw"
PASSWORD = "correct-horse-battery"
NEW_PASSWORD = "another-strong-passphrase"
ATTACKER = "attacker-chosen-password"


# --- the access log --------------------------------------------------------------


def _access_line(path: str) -> str:
    install_access_log_redaction()
    logger = logging.getLogger("uvicorn.access")
    record = logger.makeRecord(
        "uvicorn.access", logging.INFO, __file__, 0,
        '%s - "%s %s HTTP/%s" %d', ("203.0.113.5:5000", "GET", path, "1.1", 200), None,
    )
    for log_filter in logger.filters:
        log_filter.filter(record)
    return record.getMessage()


def test_access_log_redacts_a_token_in_an_invitation_or_reset_path() -> None:
    for path in (
        f"/api/auth/invitations/{TOKEN}",
        f"/api/auth/invitations/{TOKEN}/accept",
        f"/api/auth/password-reset/{TOKEN}",
        f"/api/auth/password-reset/{TOKEN}/confirm",
        f"/api/auth/password-reset/{TOKEN}?x=1",
    ):
        line = _access_line(path)
        assert TOKEN not in line, line
        assert "<redacted>" in line


def test_access_log_redacts_a_token_after_a_doubled_slash() -> None:
    assert TOKEN not in _access_line(f"/api/auth/invitations//{TOKEN}")
    assert TOKEN not in _access_line(f"/api/auth/password-reset//{TOKEN}/confirm")


def test_access_log_keeps_the_named_endpoints_readable() -> None:
    for path in (
        "/api/auth/invitations/describe",
        "/api/auth/invitations/accept",
        "/api/auth/password-reset/request",
        "/api/auth/password-reset/describe",
        "/api/auth/password-reset/confirm",
    ):
        assert path in _access_line(path)


def test_access_log_still_redacts_a_stream_ticket() -> None:
    assert TOKEN not in _access_line(f"/media/videos/a.mp4?ticket={TOKEN}")


# --- the token is a body field, not a path segment --------------------------------


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login(client, username: str = "admin", password: str = "admin") -> str:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["token"]


def _mailer(client):
    return client.app.state.container.mailer


def _invite_and_accept(client, admin: str, email: str) -> dict:
    created = client.post("/api/admin/users", json={"email": email, "role": "marker"}, headers=_headers(admin))
    assert created.status_code == 201, created.text
    token = _mailer(client).last_token()
    described = client.post("/api/auth/invitations/describe", json={"token": token})
    assert described.status_code == 200, described.text
    assert described.json()["valid"] is True and described.json()["email"] == email
    accepted = client.post("/api/auth/invitations/accept", json={"token": token, "password": PASSWORD})
    assert accepted.status_code == 200, accepted.text
    return created.json()["user"]


def test_invitation_and_reset_take_the_token_in_the_body(tmp_path) -> None:
    client = build_test_client(tmp_path)
    admin = _login(client)
    user = _invite_and_accept(client, admin, "body@example.edu")

    sent = client.post(f"/api/admin/users/{user['id']}/send-password-reset", headers=_headers(admin))
    assert sent.status_code == 200, sent.text
    token = _mailer(client).last_token()
    described = client.post("/api/auth/password-reset/describe", json={"token": token})
    assert described.status_code == 200 and described.json()["valid"] is True
    confirmed = client.post("/api/auth/password-reset/confirm", json={"token": token, "password": NEW_PASSWORD})
    assert confirmed.status_code == 200, confirmed.text
    assert _login(client, "body@example.edu", NEW_PASSWORD)


def test_the_token_in_path_routes_are_gone(tmp_path) -> None:
    client = build_test_client(tmp_path)
    signed_in = _headers(_login(client))
    old_routes = (
        ("get", f"/api/auth/invitations/{TOKEN}"),
        ("post", f"/api/auth/invitations/{TOKEN}/accept"),
        ("get", f"/api/auth/password-reset/{TOKEN}"),
        ("post", f"/api/auth/password-reset/{TOKEN}/confirm"),
    )
    for method, path in old_routes:
        # Signed in, so the answer is the router's: there is no such route.
        answer = getattr(client, method)(path, headers=signed_in, **({"json": {"password": PASSWORD}} if method == "post" else {}))
        assert answer.status_code in (404, 405), (path, answer.status_code)
        # And it is no longer open: only the named link endpoints are.
        anonymous = getattr(client, method)(path, **({"json": {"password": PASSWORD}} if method == "post" else {}))
        assert anonymous.status_code == 401, (path, anonymous.status_code)


def test_only_the_named_link_endpoints_are_open() -> None:
    from app.api.dependencies import is_open_path

    for path in (
        "/api/auth/invitations/describe",
        "/api/auth/invitations/accept",
        "/api/auth/password-reset/request",
        "/api/auth/password-reset/describe",
        "/api/auth/password-reset/confirm",
    ):
        assert is_open_path(path), path
    for path in (
        "/api/auth/password-reset-admin",
        "/api/auth/password-resets",
        "/api/auth/invitations/anything",
        "/api/auth/invitations/describe/extra",
    ):
        assert not is_open_path(path), path


def test_a_missing_token_is_a_validation_error(tmp_path) -> None:
    client = build_test_client(tmp_path)
    assert client.post("/api/auth/invitations/describe", json={}).status_code == 400
    assert client.post("/api/auth/password-reset/confirm", json={"password": PASSWORD}).status_code == 400


# --- a change to the account's access voids its links -----------------------------


def _reset_token(client, admin: str, user_id: str) -> str:
    sent = client.post(f"/api/admin/users/{user_id}/send-password-reset", headers=_headers(admin))
    assert sent.status_code == 200, sent.text
    return _mailer(client).last_token()


def _confirm(client, token: str):
    return client.post("/api/auth/password-reset/confirm", json={"token": token, "password": ATTACKER})


def test_a_reset_link_dies_when_the_owner_changes_the_password(tmp_path) -> None:
    client = build_test_client(tmp_path)
    admin = _login(client)
    user = _invite_and_accept(client, admin, "owner@example.edu")
    reset = _reset_token(client, admin, user["id"])
    own = _login(client, "owner@example.edu", PASSWORD)
    changed = client.post(
        "/api/auth/password",
        json={"currentPassword": PASSWORD, "newPassword": NEW_PASSWORD},
        headers=_headers(own),
    )
    assert changed.status_code == 200, changed.text

    assert client.post("/api/auth/password-reset/describe", json={"token": reset}).json()["valid"] is False
    assert _confirm(client, reset).status_code == 410
    assert _login(client, "owner@example.edu", NEW_PASSWORD)


def test_a_reset_link_dies_when_the_account_is_suspended(tmp_path) -> None:
    client = build_test_client(tmp_path)
    admin = _login(client)
    user = _invite_and_accept(client, admin, "suspended@example.edu")
    reset = _reset_token(client, admin, user["id"])
    assert client.post(f"/api/admin/users/{user['id']}/disable", headers=_headers(admin)).status_code == 200
    assert client.post(f"/api/admin/users/{user['id']}/enable", headers=_headers(admin)).status_code == 200

    assert _confirm(client, reset).status_code == 410
    assert _login(client, "suspended@example.edu", PASSWORD)
