"""The last active administrator survives two admins removing each other at once.

``UserAdminService`` refuses to demote, disable or delete the last active
administrator. Judged on a count read before the write, two admins acting on
each other at the same moment each saw the other still active, both writes
landed, and the deployment was left with no administrator — every
``/api/admin/*`` route unreachable, recovery only by editing the database.

The race is forced, not hoped for. Every change to an account goes through
``UserRepository.update`` or ``UserRepository.delete``, so the rendezvous below
holds each request at that write until the other request has reached its own
write too: the interleaving where both have already judged the rule. A
correct implementation never lets the second request get that far before the
first commits; the rendezvous then times out and lets the first through.

Each request runs in its own container, with its own engine, the way two API
processes would. The SQLite case always runs; the PostgreSQL case runs when
``OSCE_TEST_POSTGRES_URL`` names a disposable database (a fresh schema per
test, as in ``test_alembic_migrations.py``), because a rule that holds on
SQLite's single writer can still fail under PostgreSQL's row-level locking.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from app.core.config import Settings
from app.core.security import hash_password
from app.domain.users import UserRole, UserStatus
from app.services.container import AppContainer, create_container
from app.services.user_admin_service import LastAdminError
from tests.fixtures.mail import RecordingEmailSender


RENDEZVOUS_TIMEOUT_SECONDS = 1.0


def _sqlite_url(_tmp_path: Path) -> str:
    return ""  # build_test_client's default: the SQLite file under the storage root


def _postgres_url(_tmp_path: Path) -> str:
    url = os.environ.get("OSCE_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("OSCE_TEST_POSTGRES_URL must point to a disposable PostgreSQL database")
    schema = f"osce_test_{uuid4().hex}"
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    finally:
        engine.dispose()
    return make_url(url).update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)


BACKENDS = [pytest.param(_sqlite_url, id="sqlite"), pytest.param(_postgres_url, id="postgresql")]


def _api_process(tmp_path: Path, database_url: str) -> AppContainer:
    """One API process: its own container and engine over the shared database."""
    settings = Settings(
        root_dir=tmp_path,
        backend_root=tmp_path,
        auth_bcrypt_rounds=4,
        default_admin_password="admin",
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        scorer_python_bin="python",
        app_database_url=database_url,
        database_url="",
    )
    return create_container(settings, mailer=RecordingEmailSender())


def _force_both_to_judge_before_either_writes(*containers: AppContainer) -> None:
    """Hold each account write until the other process reaches its own, or
    until ``RENDEZVOUS_TIMEOUT_SECONDS`` passes (the other is waiting on us)."""
    arrived = 0
    both_arrived = asyncio.Event()

    def rendezvous(write):
        async def held(*args, **kwargs):
            nonlocal arrived
            arrived += 1
            if arrived >= 2:
                both_arrived.set()
            try:
                await asyncio.wait_for(both_arrived.wait(), RENDEZVOUS_TIMEOUT_SECONDS)
            except TimeoutError:
                pass
            return await write(*args, **kwargs)

        return held

    for container in containers:
        repository = container.user_admin.repository
        repository.update = rendezvous(repository.update)
        repository.delete = rendezvous(repository.delete)


def _remove(container: AppContainer, target_id: str, action: str, *, actor_id: str):
    service = container.user_admin
    if action == "disable":
        return service.set_status(target_id, UserStatus.DISABLED, actor_id=actor_id)
    if action == "demote":
        return service.update_user(target_id, role=UserRole.MARKER, actor_id=actor_id)
    if action == "delete":
        return service.delete_user(target_id, actor_id=actor_id)
    raise AssertionError(action)


async def _active_admin_ids(container: AppContainer) -> set[str]:
    return {
        row.id
        for row in await container.users.list_all()
        if row.role == UserRole.ADMIN.value and row.status == UserStatus.ACTIVE.value
    }


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize(
    ("first_action", "second_action"),
    [("disable", "disable"), ("demote", "disable"), ("delete", "demote"), ("delete", "delete")],
)
def test_two_admins_removing_each_other_at_once_leave_one_active_admin(
    tmp_path, backend, first_action, second_action
) -> None:
    database_url = backend(tmp_path)
    first, second = _api_process(tmp_path, database_url), _api_process(tmp_path, database_url)

    async def scenario() -> tuple[list[object], set[str], str, str]:
        try:
            await first.artifacts.ensure_storage_layout()
            await first.user_admin.ensure_bootstrap_admin()
            await second.orm_database.initialize()
            alice = await first.users.find_by_login("admin")
            bob = await first.users.create(
                username="bob",
                email="bob@example.edu",
                display_name="Bob",
                role=UserRole.ADMIN,
                status=UserStatus.ACTIVE,
                password_hash=hash_password("correct-horse-battery", rounds=4),
            )
            _force_both_to_judge_before_either_writes(first, second)
            outcomes = await asyncio.wait_for(
                asyncio.gather(
                    _remove(first, bob.id, first_action, actor_id=alice.id),
                    _remove(second, alice.id, second_action, actor_id=bob.id),
                    return_exceptions=True,
                ),
                timeout=60,
            )
            return list(outcomes), await _active_admin_ids(first), alice.id, bob.id
        finally:
            await first.orm_database.shutdown()
            await second.orm_database.shutdown()

    outcomes, active_admins, alice_id, bob_id = asyncio.run(scenario())

    assert len(active_admins) == 1, f"outcomes={outcomes!r}; active admins left: {active_admins}"
    refused = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert len(refused) == 1 and isinstance(refused[0], LastAdminError), outcomes
    assert refused[0].status_code == 409
    # Whoever was refused is the one still standing.
    winner = alice_id if outcomes[1] is refused[0] else bob_id
    assert active_admins == {winner}
