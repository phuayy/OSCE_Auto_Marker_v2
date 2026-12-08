"""The last active administrator survives two administrators racing (M2).

``UserAdminService`` refuses to demote, disable or delete the last active
administrator. That rule ranges over every admin row, so it only holds if the
count it reads and the write it allows happen in one transaction that no other
admin change can interleave with. It used to count in one transaction and
write in another: two admins disabling each other at the same moment both
counted two, both writes landed, and the deployment was left with none —
every ``/api/admin/*`` route unreachable, recovery by hand in the database.

Each test runs the two requests through two containers over one database, the
way two API processes would, so a lock held in Python memory cannot pass it.
The window is forced open: each account write waits until the other request
has reached its own write too (or a second has passed). Without the database
holding the admin set still, both requests are past their check by then.
With it, the second request waits at the lock, the first commits, and the
second counts one admin left and is refused.

The scenario runs on SQLite always and on PostgreSQL when
``OSCE_TEST_POSTGRES_URL`` names a disposable database (a fresh schema per
test; nothing else is touched).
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

ACTIONS = {
    "disable": lambda admin, target, actor: admin.set_status(target, UserStatus.DISABLED, actor_id=actor),
    "demote": lambda admin, target, actor: admin.update_user(target, role=UserRole.MARKER, actor_id=actor),
    "delete": lambda admin, target, actor: admin.delete_user(target, actor_id=actor),
}


def _postgres_schema_url() -> str:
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


@pytest.fixture(params=["sqlite", "postgresql"])
def database_url(request) -> str:
    return "" if request.param == "sqlite" else _postgres_schema_url()


def _container(tmp_path: Path, database_url: str) -> AppContainer:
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


def _meet_before_writing(containers: list[AppContainer]) -> None:
    """Hold every account write until both requests have reached one, or the
    timeout passes: on a racy implementation both are then past their check."""
    arrived: list[str] = []
    both_here = asyncio.Event()

    def hold(write):
        async def held(*args, **kwargs):
            arrived.append(write.__name__)
            if len(arrived) >= 2:
                both_here.set()
            try:
                await asyncio.wait_for(both_here.wait(), RENDEZVOUS_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                pass
            return await write(*args, **kwargs)

        return held

    for container in containers:
        container.users.update = hold(container.users.update)
        container.users.delete = hold(container.users.delete)


async def _active_admin_ids(container: AppContainer) -> set[str]:
    return {
        user["id"]
        for user in await container.user_admin.list_users()
        if user["role"] == UserRole.ADMIN.value and user["status"] == UserStatus.ACTIVE.value
    }


@pytest.mark.parametrize(
    "first, second",
    [("disable", "disable"), ("demote", "demote"), ("delete", "delete"), ("disable", "delete"), ("demote", "delete")],
)
def test_two_admins_removing_each_other_at_once_leave_one_active_admin(tmp_path, database_url, first, second) -> None:
    async def scenario() -> tuple[list[object], set[str], str, str]:
        one, two = _container(tmp_path, database_url), _container(tmp_path, database_url)
        try:
            await one.artifacts.ensure_storage_layout()
            await one.auth.initialize()
            await one.user_admin.ensure_bootstrap_admin()
            await two.auth.initialize()
            (alice,) = await _active_admin_ids(one)
            bob = (
                await one.users.create(
                    username="bob",
                    email="bob@example.edu",
                    display_name="",
                    role=UserRole.ADMIN,
                    status=UserStatus.ACTIVE,
                    password_hash=hash_password("correct-horse-battery", 4),
                )
            ).id

            _meet_before_writing([one, two])
            outcomes = await asyncio.gather(
                ACTIONS[first](one.user_admin, bob, alice),   # alice removes bob through one process ...
                ACTIONS[second](two.user_admin, alice, bob),  # ... while bob removes alice through another
                return_exceptions=True,
            )
            return list(outcomes), await _active_admin_ids(one), alice, bob
        finally:
            await one.orm_database.shutdown()
            await two.orm_database.shutdown()

    outcomes, active_admins, alice, bob = asyncio.run(scenario())

    assert len(active_admins) == 1, f"outcomes={outcomes!r}; active admins left: {active_admins}"
    unexpected = [o for o in outcomes if isinstance(o, BaseException) and not isinstance(o, LastAdminError)]
    assert not unexpected, unexpected
    refused = [index for index, outcome in enumerate(outcomes) if isinstance(outcome, LastAdminError)]
    assert len(refused) == 1, outcomes
    error = outcomes[refused[0]]
    assert error.status_code == 409
    assert "last active administrator" in error.message
    # The refused request is the one aimed at the admin still standing.
    assert active_admins == {(bob, alice)[refused[0]]}
