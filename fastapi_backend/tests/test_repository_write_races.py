"""Two processes writing the same row at the same moment both succeed.

Several repositories read a row, then inserted it when it was missing or wrote
back the copy they had read. Two requests at once then either failed on the
unique key (a 500 on a deployment's first save) or lost one of the two changes.

The overlap is forced: each process has its own engine, and a transaction is
held open just before its commit until the other one has got that far too. A
writer that has to wait for the first never arrives there, so the hold gives up
after a moment and lets the first one commit. PostgreSQL runs when
``OSCE_TEST_POSTGRES_URL`` names a disposable database, as in
``test_last_admin_race.py``.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import func, select

from app.database.models import ExaminerRecord, UserRecord
from app.database.orm import OrmDatabase
from app.llm.custom import CustomProviderSpec
from app.repositories.app_settings_repository import AppSettingsRepository
from app.repositories.assessment_repository import AssessmentRepository
from app.repositories.custom_provider_repository import CustomProviderRepository
from app.repositories.notification_repository import NotificationRepository
from app.repositories.provider_credential_repository import ProviderCredentialRepository
from app.repositories.user_settings_repository import UserSettingsRepository
from tests.test_last_admin_race import BACKENDS

HOLD_SECONDS = 0.5


def hold_commits(*databases: OrmDatabase) -> None:
    arrived = 0
    all_arrived = asyncio.Event()

    def held(real):
        @asynccontextmanager
        async def transaction():
            nonlocal arrived
            async with real() as session:
                yield session
                arrived += 1
                if arrived >= len(databases):
                    all_arrived.set()
                try:
                    await asyncio.wait_for(all_arrived.wait(), HOLD_SECONDS)
                except TimeoutError:
                    pass

        return transaction

    for database in databases:
        database.transaction = held(database.transaction)


def race(tmp_path, backend, repository_class, prepare, first, second, verify) -> None:
    """Run ``first`` and ``second`` at once, each on its own engine, then
    ``verify(repository, outcomes)`` on a third."""
    url = backend(tmp_path) or tmp_path / "race.sqlite3"

    async def scenario() -> None:
        databases = [OrmDatabase(url) for _ in range(3)]
        for database in databases:
            await database.initialize()
        async with databases[2].transaction() as db:
            db.add(UserRecord(id="u1", username="u1", email="u1@example.edu", display_name="U", role="marker", status="active"))
        checker = repository_class(databases[2])
        if prepare is not None:
            await prepare(checker)
        hold_commits(*databases[:2])
        outcomes = await asyncio.wait_for(
            asyncio.gather(
                first(repository_class(databases[0])), second(repository_class(databases[1])), return_exceptions=True
            ),
            timeout=30,
        )
        assert not [outcome for outcome in outcomes if isinstance(outcome, BaseException)], outcomes
        await verify(checker, outcomes)

    asyncio.run(scenario())


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("already_stored", [False, True])
def test_two_personal_settings_saved_at_once_are_both_kept(tmp_path, backend, already_stored) -> None:
    async def verify(repository, _outcomes) -> None:
        kept = {"scoreDisplay": "raw"} if already_stored else {}
        assert await repository.overrides_for("u1") == {**kept, "llmMarkingMode": "panel", "transcriptionEngine": "whisperx"}

    race(
        tmp_path, backend, UserSettingsRepository,
        (lambda r: r.set_overrides("u1", {"scoreDisplay": "raw"})) if already_stored else None,
        lambda r: r.set_overrides("u1", {"llmMarkingMode": "panel"}),
        lambda r: r.set_overrides("u1", {"transcriptionEngine": "whisperx"}),
        verify,
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_first_two_deployment_settings_saves_both_land(tmp_path, backend) -> None:
    async def verify(repository, outcomes) -> None:
        stored = await repository.get_all()
        assert stored["scoreDisplay"] in {"raw", "percent"}
        assert stored["llmMarkingMode"] == "panel" and stored["transcriptionEngine"] == "whisperx"
        # Each save answers with what it just wrote, not with a cached copy.
        assert outcomes[0]["llmMarkingMode"] == "panel" and outcomes[1]["transcriptionEngine"] == "whisperx"

    race(
        tmp_path, backend, AppSettingsRepository, None,
        # The shared key is named first by one save and last by the other.
        lambda r: r.set_values({"scoreDisplay": "raw", "llmMarkingMode": "panel"}),
        lambda r: r.set_values({"transcriptionEngine": "whisperx", "scoreDisplay": "percent"}),
        verify,
    )


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_first_key_for_a_provider_saved_twice_at_once(tmp_path, backend) -> None:
    def save(last4: str):
        return lambda r: r.upsert("openai", ciphertext=f"c-{last4}", nonce="n", key_fingerprint="k", last4=last4)

    async def verify(repository, _outcomes) -> None:
        (record,) = await repository.list_all()
        assert record.last4 in {"1111", "2222"} and record.ciphertext == f"c-{record.last4}"

    race(tmp_path, backend, ProviderCredentialRepository, None, save("1111"), save("2222"), verify)


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_custom_provider_created_twice_at_once(tmp_path, backend) -> None:
    def save(label: str):
        spec = CustomProviderSpec.from_raw({"id": "campus", "label": label, "baseUrl": "https://llm.example.edu/v1"})
        return lambda r: r.upsert(spec)

    async def verify(repository, _outcomes) -> None:
        (record,) = await repository.list_all()
        assert record.label in {"One", "Two"} and repository.to_spec(record).label == record.label

    race(tmp_path, backend, CustomProviderRepository, None, save("One"), save("Two"), verify)


@pytest.mark.parametrize("backend", BACKENDS)
def test_the_first_two_assessments_are_stored_at_once(tmp_path, backend) -> None:
    def store(session_id: str):
        return lambda r: r.upsert_assessment(
            session={"id": session_id, "name": session_id},
            results=[{"resultType": "content", "scoreTotal": 1, "scoreMax": 2}],
        )

    async def verify(repository, _outcomes) -> None:
        assert {row["sessionId"] for row in await repository.list_result_rows()} == {"s1", "s2"}
        async with repository.database.session() as db:
            assert await db.scalar(select(func.count()).select_from(ExaminerRecord)) == 1

    race(tmp_path, backend, AssessmentRepository, None, store("s1"), store("s2"), verify)


@pytest.mark.parametrize("backend", BACKENDS)
def test_dismissing_all_from_two_tabs_counts_each_notification_once(tmp_path, backend) -> None:
    async def three(repository) -> None:
        for _ in range(3):
            await repository.create("t", "b")

    async def verify(repository, outcomes) -> None:
        assert sorted(outcomes) == [0, 3]
        assert await repository.unread_count(viewer_id="u1") == 0
        assert await repository.mark_all_read(viewer_id="u1") == 0

    dismiss_all = lambda r: r.mark_all_read(viewer_id="u1")  # noqa: E731
    race(tmp_path, backend, NotificationRepository, three, dismiss_all, dismiss_all, verify)


@pytest.mark.parametrize("backend", BACKENDS)
def test_dismissing_all_while_a_session_is_deleted_skips_its_notifications(tmp_path, backend) -> None:
    async def two(repository) -> None:
        await repository.create("t", "b", session_id="going")
        await repository.create("t", "b")

    async def dismiss_all(repository) -> int:
        await asyncio.sleep(0.05)
        return await repository.mark_all_read(viewer_id="u1")

    async def verify(repository, outcomes) -> None:
        assert outcomes == [1, 1]
        assert await repository.unread_count(viewer_id="u1") == 0

    race(tmp_path, backend, NotificationRepository, two, lambda r: r.delete_for_session("going"), dismiss_all, verify)


def test_rotating_a_key_keeps_its_creation_date_and_drops_the_old_test_verdict(tmp_path) -> None:
    async def scenario() -> None:
        repository = ProviderCredentialRepository(OrmDatabase(tmp_path / "x.sqlite3"))
        await repository.upsert("openai", ciphertext="a", nonce="n", key_fingerprint="k", last4="1111", updated_by="ann")
        await repository.record_test("openai", ok=False, error="401")
        before = await repository.get("openai")
        await repository.upsert("openai", ciphertext="b", nonce="m", key_fingerprint="k2", last4="2222")
        after = await repository.get("openai")
        assert after.created_at == before.created_at and after.updated_at > before.updated_at
        assert (after.ciphertext, after.nonce, after.key_fingerprint, after.last4) == ("b", "m", "k2", "2222")
        assert (after.updated_by, after.last_tested_at, after.last_test_ok, after.last_test_error) == (None,) * 4

    asyncio.run(scenario())
