"""An admin's disable or delete wins over a password being set at that moment.

Accepting an invitation, following a reset link and changing one's own password
each judge the account, spend a bcrypt hash, then write. Judged only before the
hash, an account disabled in between came back active, and one deleted in
between failed the request with an ``AssertionError``.

Every interleaving is forced, with two containers and two engines, the way two
API processes would meet. The PostgreSQL cases run when
``OSCE_TEST_POSTGRES_URL`` names a disposable database.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import timedelta

import pytest

import app.services.user_admin_service as user_admin_module
from app.core.exceptions import AppError
from app.core.security import hash_action_token, hash_password, verify_password
from app.database.models import utc_now
from app.domain.users import ActionTokenPurpose, UserRole, UserStatus
from tests.test_last_admin_race import BACKENDS, _api_process, _remove


OLD_PASSWORD = "correct-horse-battery"
NEW_PASSWORD = "brand-new-password-1"
RAW_TOKEN = "raw-action-token"

FLOWS = ["accept", "reset", "change"]
ACTIONS = ["disable", "delete"]


async def _account(container, flow: str):
    """The account the flow acts on. An administrator, so the row is among those
    ``active_admins_locked`` holds and a wrong lock order would deadlock."""
    invited = flow == "accept"
    user = await container.users.create(
        username="bob",
        email="bob@example.edu",
        display_name="Bob",
        role=UserRole.ADMIN,
        status=UserStatus.INVITED if invited else UserStatus.ACTIVE,
        password_hash=None if invited else hash_password(OLD_PASSWORD, rounds=4),
    )
    if flow != "change":
        await container.users.issue_token(
            user_id=user.id,
            purpose=ActionTokenPurpose.INVITE if invited else ActionTokenPurpose.PASSWORD_RESET,
            token_hash=hash_action_token(RAW_TOKEN),
            expires_at=utc_now() + timedelta(hours=1),
        )
    return user


def _set_password(container, flow: str, user_id: str):
    service = container.user_admin
    if flow == "accept":
        return service.accept_invitation(RAW_TOKEN, password=NEW_PASSWORD)
    if flow == "reset":
        return service.reset_password(RAW_TOKEN, password=NEW_PASSWORD)
    return service.change_own_password(user_id, current_password=OLD_PASSWORD, new_password=NEW_PASSWORD)


def _race(tmp_path, backend, flow: str, scenario):
    """Run ``scenario(link process, admin process, user, admin id)``; answers its
    result and the account row left behind."""
    url = backend(tmp_path)
    ours, theirs = _api_process(tmp_path, url), _api_process(tmp_path, url)

    async def run():
        try:
            await ours.artifacts.ensure_storage_layout()
            await ours.auth.initialize()
            await ours.user_admin.ensure_bootstrap_admin()
            await theirs.orm_database.initialize()
            admin = await ours.users.find_by_login("admin")
            user = await _account(ours, flow)
            result = await asyncio.wait_for(scenario(ours, theirs, user, admin.id), timeout=60)
            await ours.user_admin.drain()
            return result, await ours.users.get(user.id)
        finally:
            await ours.orm_database.shutdown()
            await theirs.orm_database.shutdown()

    return asyncio.run(run())


def _assert_admin_won(action: str, outcome, row) -> None:
    if action == "delete":
        assert row is None
    else:
        assert row.status == UserStatus.DISABLED.value, f"the disabled account is {row.status}; outcome={outcome!r}"


def _during_the_hash(monkeypatch, flow: str, meanwhile):
    """A scenario whose ``meanwhile`` runs between the judgement and the write."""

    async def scenario(ours, theirs, user, admin_id):
        hashing, resume = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def held_hash(password, rounds):
            loop.call_soon_threadsafe(hashing.set)
            assert resume.wait(30)
            return hash_password(password, rounds)

        with monkeypatch.context() as patch:
            patch.setattr(user_admin_module, "hash_password", held_hash)
            call = asyncio.create_task(_set_password(ours, flow, user.id))
            await asyncio.wait_for(hashing.wait(), 30)
            try:
                await meanwhile(theirs, user, admin_id)
            finally:
                resume.set()
            return (await asyncio.gather(call, return_exceptions=True))[0]

    return scenario


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("flow", FLOWS)
def test_an_account_removed_while_the_password_is_hashed_stays_removed(tmp_path, monkeypatch, backend, flow, action) -> None:
    async def remove(theirs, user, admin_id):
        await _remove(theirs, user.id, action, actor_id=admin_id)

    outcome, row = _race(tmp_path, backend, flow, _during_the_hash(monkeypatch, flow, remove))

    _assert_admin_won(action, outcome, row)
    assert isinstance(outcome, AppError) and outcome.status_code in {404, 409, 410}, repr(outcome)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("flow", FLOWS)
def test_a_removal_that_meets_an_uncommitted_password_write_still_applies(tmp_path, backend, flow, action) -> None:
    """The other order: the password write is in its transaction when the admin acts."""

    async def scenario(ours, theirs, user, admin_id):
        removal: list[asyncio.Task] = []
        update = ours.users.update

        async def update_then_meet(*args, **kwargs):
            updated = await update(*args, **kwargs)
            removal.append(asyncio.create_task(_remove(theirs, user.id, action, actor_id=admin_id)))
            await asyncio.sleep(0.3)
            return updated

        ours.users.update = update_then_meet
        outcome = (await asyncio.gather(_set_password(ours, flow, user.id), return_exceptions=True))[0]
        await removal[0]
        return outcome

    outcome, row = _race(tmp_path, backend, flow, scenario)

    assert isinstance(outcome, dict), repr(outcome)
    _assert_admin_won(action, outcome, row)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("flow", FLOWS)
def test_a_password_write_that_meets_an_uncommitted_removal_is_refused(tmp_path, backend, flow, action) -> None:
    async def scenario(ours, theirs, user, admin_id):
        removing = asyncio.Event()
        name = "update" if action == "disable" else "delete"
        write = getattr(theirs.users, name)

        async def write_then_wait(*args, **kwargs):
            result = await write(*args, **kwargs)
            removing.set()
            await asyncio.sleep(0.5)
            return result

        setattr(theirs.users, name, write_then_wait)
        removal = asyncio.create_task(_remove(theirs, user.id, action, actor_id=admin_id))
        await asyncio.wait_for(removing.wait(), 30)
        outcome = (await asyncio.gather(_set_password(ours, flow, user.id), return_exceptions=True))[0]
        await removal
        return outcome

    outcome, row = _race(tmp_path, backend, flow, scenario)

    _assert_admin_won(action, outcome, row)
    assert isinstance(outcome, AppError) and outcome.status_code in {404, 409, 410}, repr(outcome)


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_reset_wins_over_a_change_made_with_the_old_password(tmp_path, monkeypatch, backend) -> None:
    """The owner recovers the account while someone holding the old password is
    changing it: the change was judged against a password that no longer stands."""

    async def recover(theirs, user, _admin_id):
        def recovered(row) -> None:
            row.password_hash = hash_password("the-owners-new-password", rounds=4)
            row.token_version += 1

        await theirs.users.update(user.id, recovered)

    outcome, row = _race(tmp_path, backend, "change", _during_the_hash(monkeypatch, "change", recover))

    assert verify_password("the-owners-new-password", row.password_hash)
    assert isinstance(outcome, AppError) and outcome.status_code == 409, repr(outcome)


@pytest.mark.parametrize("flow", ["accept", "reset"])
def test_two_clicks_on_one_link_set_one_password(tmp_path, flow) -> None:
    async def scenario(ours, theirs, user, _admin_id):
        return await asyncio.gather(
            _set_password(ours, flow, user.id), _set_password(theirs, flow, user.id), return_exceptions=True
        )

    outcomes, row = _race(tmp_path, BACKENDS[0].values[0], flow, scenario)

    refused = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert len(refused) == 1 and refused[0].status_code == 410, outcomes
    assert row.status == UserStatus.ACTIVE.value and verify_password(NEW_PASSWORD, row.password_hash)


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("sender", ["admin", "public"])
def test_a_reset_link_judged_before_a_removal_does_not_outlive_it(tmp_path, backend, action, sender) -> None:
    """A suspension voids the account's links. One recorded just after it, on a
    judgement made just before, came back to life when the account did."""

    async def scenario(ours, theirs, user, admin_id):
        issue = ours.users.issue_token
        reached, removal = asyncio.Event(), []

        async def issue_after_the_removal(**fields):
            reached.set()
            # Bounded: a correct writer holds the lock here, so the removal waits for it.
            await asyncio.wait(removal, timeout=1)
            return await issue(**fields)

        async def remove_once_judged():
            await reached.wait()
            await _remove(theirs, user.id, action, actor_id=admin_id)

        ours.users.issue_token = issue_after_the_removal
        removal.append(asyncio.create_task(remove_once_judged()))
        if sender == "admin":
            send = ours.user_admin.send_password_reset(user.id)
        else:
            send = ours.user_admin.request_password_reset(user.email)
        sent = (await asyncio.gather(send, return_exceptions=True))[0]
        await ours.user_admin.drain()
        await removal[0]
        if action == "disable":
            await theirs.user_admin.set_status(user.id, UserStatus.ACTIVE, actor_id=admin_id)
        token = ours.mailer.last_token() if ours.mailer.sent else "never-sent"
        used = (await asyncio.gather(ours.user_admin.reset_password(token, password=NEW_PASSWORD), return_exceptions=True))[0]
        return sent, used

    (sent, used), _row = _race(tmp_path, backend, "change", scenario)

    assert not isinstance(sent, Exception) or isinstance(sent, AppError), repr(sent)
    assert isinstance(used, AppError) and used.status_code == 410, f"the link still works: {used!r}"


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("flow", ["accept", "admin reset", "public reset"])
def test_no_link_is_sent_to_an_account_removed_after_it_was_looked_up(tmp_path, caplog, backend, flow, action) -> None:
    async def scenario(ours, theirs, user, admin_id):
        lookup = "find_by_login" if flow == "public reset" else "get"
        read, reads = getattr(ours.users, lookup), []

        async def read_then_removed(key):
            row = await read(key)
            if not reads:
                reads.append(key)
                await _remove(theirs, user.id, action, actor_id=admin_id)
            return row

        setattr(ours.users, lookup, read_then_removed)
        if flow == "accept":
            call = ours.user_admin.resend_invite(user.id)
        elif flow == "admin reset":
            call = ours.user_admin.send_password_reset(user.id)
        else:
            call = ours.user_admin.request_password_reset(user.email)
        outcome = (await asyncio.gather(call, return_exceptions=True))[0]
        await ours.user_admin.drain()
        return outcome, len(ours.mailer.sent)

    (outcome, mails), _row = _race(tmp_path, backend, "accept" if flow == "accept" else "change", scenario)

    assert mails == 0
    if flow == "public reset":
        assert outcome is None, "the public request must not say why"
        assert not [record for record in caplog.records if record.levelname == "ERROR"]
    else:
        assert isinstance(outcome, AppError) and outcome.status_code in {404, 409}, repr(outcome)
