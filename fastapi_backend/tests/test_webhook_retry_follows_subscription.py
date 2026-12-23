"""A webhook retry follows the subscription as it is now, and a test delivery is recorded.

The URL and the secret used to be read once, before the first attempt, so a
rotation, a move, a deactivation or a delete made during the backoff changed
nothing for the retries already under way.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.database.models import WebhookDeliveryRecord
from app.database.orm import OrmDatabase
from app.repositories.webhook_repository import WebhookRepository
from app.services.webhook_dispatcher import SIGNATURE_HEADER, WebhookDispatcher, verify_signature
from tests.test_last_admin_race import BACKENDS
from tests.test_routes import build_test_client
from tests.test_webhook_dispatcher import _NOTIFICATION, _StubClient, _StubResponse, _dispatcher, _settings


OLD_URL = "http://hooks.example.com/old"
NEW_URL = "http://hooks.example.com/new"


def _signed_with(request: dict, secret: str) -> bool:
    return verify_signature(secret, request["headers"][SIGNATURE_HEADER], request["body"])


def _retry_after(tmp_path, change, *, active: bool = True, attempts: int = 3, event: str = "scoring.completed"):
    """Fail every attempt, run ``change(repository, id)`` during the first
    backoff; answers (requests sent, original secret, what change returned)."""

    async def scenario():
        client = _StubClient([_StubResponse(503)] * attempts)
        dispatcher, repository = _dispatcher(tmp_path, client, webhook_max_attempts=attempts)
        subscription = await repository.create(url=OLD_URL, active=active)
        changed = []
        post = client.post

        async def post_then_change(*args, **kwargs):
            response = await post(*args, **kwargs)
            if not changed:
                changed.append(await change(repository, subscription["id"]))
            return response

        client.post = post_then_change
        assert await dispatcher.deliver(subscription, event, _NOTIFICATION) is False
        return client.requests, subscription["secret"], changed[0]

    return asyncio.run(scenario())


def test_a_retry_is_signed_with_the_rotated_secret(tmp_path) -> None:
    requests, old_secret, rotated = _retry_after(tmp_path, lambda repo, sid: repo.rotate_secret(sid))
    assert _signed_with(requests[0], old_secret)
    assert [_signed_with(request, rotated["secret"]) for request in requests[1:]] == [True, True]


def test_a_retry_goes_to_the_new_address(tmp_path) -> None:
    requests, *_ = _retry_after(tmp_path, lambda repo, sid: repo.update(sid, url=NEW_URL))
    assert [request["url"] for request in requests] == [OLD_URL, NEW_URL, NEW_URL]


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda repo, sid: repo.update(sid, url=OLD_URL, active=False), id="deactivated"),
        pytest.param(lambda repo, sid: repo.delete(sid), id="deleted"),
        pytest.param(lambda repo, sid: repo.update(sid, url=OLD_URL, event_types=["session.failed"]), id="unticked"),
    ],
)
def test_a_subscription_that_no_longer_wants_the_event_is_not_retried(tmp_path, change) -> None:
    requests, *_ = _retry_after(tmp_path, change)
    assert len(requests) == 1


def test_a_test_of_an_inactive_subscription_still_retries(tmp_path) -> None:
    async def nothing(_repository, _subscription_id):
        return None

    requests, *_ = _retry_after(tmp_path, nothing, active=False)
    assert len(requests) == 3


def test_a_test_does_not_depend_on_the_event_types(tmp_path) -> None:
    """No subscription can tick the Test button's own event."""
    requests, *_ = _retry_after(
        tmp_path, lambda repo, sid: repo.update(sid, url=OLD_URL, event_types=["session.failed"]), event="webhook.test"
    )
    assert len(requests) == 3


def test_a_lookup_that_fails_costs_one_attempt_not_the_delivery(tmp_path) -> None:
    async def scenario():
        client = _StubClient([_StubResponse(503), _StubResponse(200)])
        dispatcher, repository = _dispatcher(tmp_path, client, webhook_max_attempts=3)
        subscription = await repository.create(url=OLD_URL)
        lookup, calls = repository.get_with_secret, []

        async def fail_once(subscription_id):
            calls.append(subscription_id)
            if len(calls) == 1:
                raise RuntimeError("database is restarting")
            return await lookup(subscription_id)

        repository.get_with_secret = fail_once
        return await dispatcher.deliver(subscription, "scoring.completed", _NOTIFICATION), len(client.requests)

    assert asyncio.run(scenario()) == (True, 2)


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_test_button_is_logged_and_updates_the_endpoint_health(tmp_path, backend) -> None:
    """PostgreSQL enforces the delivery log's 36-character ids, and a row it
    refuses is swallowed, so the button's delivery left no trace there."""
    client = build_test_client(tmp_path)
    token = client.post("/api/auth/login", json={"username": "admin", "password": "admin"}).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    container = client.app.state.container
    url = backend(tmp_path) or tmp_path / "webhooks.sqlite3"
    stub = _StubClient([])
    container.webhooks = WebhookRepository(OrmDatabase(url))
    container.webhook_dispatcher = WebhookDispatcher(_settings(), container.webhooks, client_factory=lambda: stub)
    webhook = asyncio.run(container.webhooks.create(url=OLD_URL, active=False))

    answer = client.post(f"/api/admin/webhooks/{webhook['id']}/test", headers=headers).json()

    assert answer["delivered"] is True
    assert answer["webhook"]["lastStatusCode"] == 200, "the delivery was not recorded"
    (delivery,) = client.get(f"/api/admin/webhooks/{webhook['id']}/deliveries", headers=headers).json()["deliveries"]
    assert delivery["eventType"] == "webhook.test"
    sent_id = json.loads(stub.requests[0]["body"])["id"]
    assert delivery["notificationId"] == sent_id
    assert len(sent_id) <= WebhookDeliveryRecord.__table__.c.notification_id.type.length
