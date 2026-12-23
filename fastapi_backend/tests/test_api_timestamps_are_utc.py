"""Every timestamp a repository hands out says it is UTC.

SQLite returns the UTC datetimes the app stores without an offset, and a
browser reads an offset-less string as local time: a new notification was
"8h ago" in Kuala Lumpur.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from app.database.orm import OrmDatabase
from app.domain.communication_rubric import RubricChangeKind
from app.llm.custom import CustomProviderSpec
from app.repositories.communication_rubric_version_repository import CommunicationRubricVersionRepository
from app.repositories.corpus_repository import CorpusRepository
from app.repositories.custom_provider_repository import CustomProviderRepository
from app.repositories.notification_repository import NotificationRepository
from app.repositories.prompt_version_repository import PromptCatalogEntry, PromptVersionRepository
from app.repositories.provider_credential_repository import ProviderCredentialRepository
from app.repositories.rubric_asset_repository import RubricAssetRepository
from app.repositories.video_repository import VideoRepository
from app.repositories.webhook_repository import WebhookRepository
from tests.test_last_admin_race import BACKENDS


def _timestamps(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key.endswith("At") and item:
                yield f"{path}.{key}", item
            else:
                yield from _timestamps(item, f"{path}.{key}")
    elif isinstance(value, list):
        for item in value:
            yield from _timestamps(item, path)


@pytest.mark.parametrize("backend", BACKENDS)
def test_timestamps_read_back_from_the_database_end_in_z(tmp_path, backend) -> None:
    async def scenario() -> dict[str, Any]:
        database = OrmDatabase(backend(tmp_path) or tmp_path / "x.sqlite3")
        notifications = NotificationRepository(database)
        await notifications.create("t", "b")
        corpora = CorpusRepository(database)
        corpus = await corpora.create("Cardiology", ["aspirin"])
        webhooks = WebhookRepository(database)
        hook = await webhooks.create(url="https://example.edu/hook")
        await webhooks.record_delivery(subscription_id=hook["id"], event_type="x", attempt=1, status="succeeded")
        versions = CommunicationRubricVersionRepository(database)
        for title in ("a", "b"):
            await versions.activate({"title": title}, change_kind=RubricChangeKind.UPLOAD, rubric_asset_id=None)
        credentials = ProviderCredentialRepository(database)
        await credentials.upsert("openai", ciphertext="c", nonce="n", key_fingerprint="k", last4="1234")
        await credentials.record_test("openai", ok=True)
        providers = CustomProviderRepository(database)
        await providers.upsert(CustomProviderSpec.from_raw({"id": "campus", "label": "C", "baseUrl": "https://llm.example.edu/v1"}))
        prompts = PromptVersionRepository(database)
        await prompts.record_if_new([PromptCatalogEntry(key="k", version="v1", text="t", source_script="s.py")])
        pdf = tmp_path / "rubric.pdf"
        pdf.write_bytes(b"%PDF")
        assets = RubricAssetRepository(database)
        asset = await assets.register_file(path=pdf, rubric_type="case_study", original_name="rubric.pdf")
        videos = VideoRepository(database)
        saved_video = await videos.save("s1", {"key": "k"}, original_name="a.mp4", safe_name="a.mp4")
        return {
            "videos": [saved_video, await videos.get_for_session("s1")],
            "notifications": await notifications.list_rows(viewer_id="u1"),
            "corpora": [await corpora.get(corpus["id"])],
            "webhooks": await webhooks.list_rows(),
            "deliveries": await webhooks.list_deliveries(hook["id"]),
            "rubricVersions": await versions.list_versions(),
            "credentials": [credentials.to_status(record) for record in await credentials.list_all()],
            "customProviders": [providers.to_spec(record).to_public() for record in await providers.list_all()],
            "promptVersions": await prompts.list_versions(),
            "rubricAssets": [await assets.read(asset.asset["id"])],
        }

    found = asyncio.run(scenario())
    for name, documents in found.items():
        stamps = list(_timestamps(documents, name))
        assert stamps, f"{name} carries no timestamp"
        assert [stamp for stamp in stamps if not stamp[1].endswith("Z")] == []
