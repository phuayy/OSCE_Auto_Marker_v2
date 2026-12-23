"""Audit 2026-09-29 follow-up: a stream ticket must die with the bearer token
that minted it.

Tickets carry their own ``tokenId``, so revoking the bearer on logout left
every ticket minted from it valid until its own expiry (600 s by default) —
long enough for a copied ``?ticket=`` media URL to keep working after the
user signed out.
"""

from __future__ import annotations

import pytest

from app.domain.users import UserStatus
from tests.test_auth_security import _login, _seed_media_file
from tests.test_routes import build_test_client
from tests.test_user_admin import GOOD_PASSWORD, MARKER_EMAIL, _activate_marker, _token


def test_logout_revokes_the_tickets_the_token_minted(tmp_path) -> None:
    client = build_test_client(tmp_path)
    _seed_media_file(client)
    token = _login(client)
    headers = {"Authorization": f"Bearer {token}"}
    ticket = client.get("/api/auth/stream-ticket", headers=headers).json()["ticket"]
    assert client.get(f"/media/scores/x.json?ticket={ticket}").status_code == 200

    assert client.post("/api/auth/logout", headers=headers).status_code == 200
    assert client.get(f"/media/scores/x.json?ticket={ticket}").status_code == 401


def test_logging_out_one_session_leaves_another_sessions_tickets_alone(tmp_path) -> None:
    client = build_test_client(tmp_path)
    _seed_media_file(client)
    first, second = _login(client), _login(client)
    ticket = client.get("/api/auth/stream-ticket", headers={"Authorization": f"Bearer {second}"}).json()["ticket"]

    assert client.post("/api/auth/logout", headers={"Authorization": f"Bearer {first}"}).status_code == 200
    assert client.get(f"/media/scores/x.json?ticket={ticket}").status_code == 200


@pytest.mark.parametrize("change", ["password", "disable and enable"])
def test_a_token_that_dies_while_its_ticket_is_minted_gets_none(tmp_path, change) -> None:
    """The route verified the token, then stamped the ticket with whatever
    version the account had by then, so a stolen token outlived the change."""
    client = build_test_client(tmp_path)
    container = client.app.state.container
    marker = _activate_marker(client, _login(client))
    bearer = _token(client, MARKER_EMAIL, GOOD_PASSWORD)
    verify = container.auth.verify_token

    async def verify_then_change(token):
        payload = await verify(token)
        if change == "password":
            await container.user_admin.change_own_password(
                marker["id"], current_password=GOOD_PASSWORD, new_password="brand-new-password-1"
            )
        else:
            await container.user_admin.set_status(marker["id"], UserStatus.DISABLED)
            await container.user_admin.set_status(marker["id"], UserStatus.ACTIVE)
        return payload

    container.auth.verify_token = verify_then_change
    answer = client.get("/api/auth/stream-ticket", headers={"Authorization": f"Bearer {bearer}"})
    assert answer.status_code == 401, answer.text
