"""Audit stage 2, M1: a custom provider's base URL is an address, never a credential.

Every signed-in marker reads ``GET /api/settings/llm-providers`` to fill the
routing dropdown, and that answer carries each custom provider's ``baseUrl`` and
``resolvedBaseUrl``, the descriptor's ``defaultBaseUrl`` and a description built
from the URL. The URL also rides in every scorer's environment and in the save
log line. A user name, password, query string or fragment in it therefore
reached all of them, although ``redact_connection_secrets`` withholds the fields
built to carry a second credential (``extraHeaders`` / ``extraQuery`` /
``extraBody``).

The definition is validated at one boundary (``CustomProviderSpec.from_raw``),
so that is where credential syntax in the URL is refused, judged with the
placeholders filled in, pointing the operator at the field that does carry it. A
row stored before the rule no longer parses and is dropped from the catalogue,
like any definition a tightened rule rejects.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from app.llm.catalog import CUSTOM_PROVIDERS_ENV_VAR
from app.llm.custom import CustomProviderError, CustomProviderSpec
from tests.test_custom_providers import (  # noqa: F401  (autouse fixtures)
    GATEWAY,
    _fake_endpoint_dns,
    _no_ambient_vendor_keys,
    build_client,
    provider_in,
)

SECRETS = ("SECRETPASS", "TOKENUSER", "QSECRET", "FRAGSECRET")

CREDENTIAL_ENDPOINTS = [
    pytest.param({"baseUrl": "https://svc-user:SECRETPASS@llm.example.edu/v1"}, "Extra headers", id="user and password"),
    pytest.param({"baseUrl": "https://TOKENUSER@llm.example.edu/v1"}, "Extra headers", id="user only"),
    pytest.param(
        {"baseUrl": "https://llm.example.edu/{region}/v1?token=QSECRET", "region": "eu"},
        "Extra query parameters",
        id="token in the query string",
    ),
    pytest.param({"baseUrl": "https://llm.example.edu/v1#FRAGSECRET"}, "fragment", id="fragment"),
    pytest.param(
        {"baseUrl": "https://{accountId}.example.edu/v1", "accountId": "svc-user:SECRETPASS@llm"},
        "Extra headers",
        id="login smuggled in through a placeholder",
    ),
]


def _leaked(text: str) -> list[str]:
    return [secret for secret in SECRETS if secret in text]


@pytest.mark.parametrize(("fields", "names_the_field"), CREDENTIAL_ENDPOINTS)
def test_an_endpoint_that_would_carry_a_credential_is_refused_without_echoing_it(
    fields: dict, names_the_field: str
) -> None:
    with pytest.raises(CustomProviderError) as error:
        CustomProviderSpec.from_raw({**GATEWAY, **fields})

    message = str(error.value)
    assert "base URL" in message
    assert names_the_field in message
    # The message is the 422 body and the warning logged for a stored row that
    # stops parsing; it must not carry the value it refuses.
    assert _leaked(message) == []


@pytest.mark.parametrize(
    "fields",
    [
        {"baseUrl": "https://llm.example.edu/v1"},
        {
            "baseUrl": "https://{region}.openai.azure.com/openai/v1",
            "region": "eastus",
            "apiVersion": "2024-10-21",
            "apiVersionQueryParam": "api-version",
        },
        {"baseUrl": "https://gateway.example.edu/accounts/@team/v1"},
    ],
    ids=["plain", "azure shaped", "at sign in the path"],
)
def test_an_endpoint_with_no_credential_in_it_is_still_accepted(fields: dict) -> None:
    CustomProviderSpec.from_raw({**GATEWAY, **fields})


def test_the_credential_still_has_a_home_in_the_fields_built_for_it() -> None:
    spec = CustomProviderSpec.from_raw(
        {
            **GATEWAY,
            "authScheme": "header",
            "authHeaderName": "api-key",
            "extraHeaders": {"Authorization": "Basic c3ZjLXVzZXI6U0VDUkVUUEFTUw=="},
            "extraQuery": {"token": "QSECRET"},
        }
    )

    assert spec.headers("k")["Authorization"] == "Basic c3ZjLXVzZXI6U0VDUkVUUEFTUw=="
    assert spec.query("k") == {"token": "QSECRET"}


def test_the_documentation_link_cannot_carry_a_login_either() -> None:
    linked = CustomProviderSpec.from_raw(
        {**GATEWAY, "documentationUrl": "https://docs.example.edu/llm?tab=keys#setup"}
    )
    assert linked.documentation_url == "https://docs.example.edu/llm?tab=keys#setup"

    with pytest.raises(CustomProviderError) as error:
        CustomProviderSpec.from_raw(
            {**GATEWAY, "documentationUrl": "https://reader:SECRETPASS@docs.example.edu/llm"}
        )
    assert "documentation URL" in str(error.value)
    assert _leaked(str(error.value)) == []


@pytest.mark.parametrize(("fields", "names_the_field"), CREDENTIAL_ENDPOINTS)
def test_a_marker_never_reads_a_credential_an_admin_put_in_the_endpoint(
    tmp_path: Path, fields: dict, names_the_field: str
) -> None:
    client = build_client(tmp_path)

    rejected = client.post(
        "/api/admin/settings/llm-providers",
        json={
            **GATEWAY,
            **fields,
            "extraHeaders": {"X-Gateway-Token": "HDRSECRET"},
        },
    )

    assert rejected.status_code == 422
    assert _leaked(rejected.text) == []
    for role in ("marker", "admin"):
        for path in ("/api/settings/llm-providers", "/api/settings"):
            body = client.get(path, headers={"x-test-role": role}).json()
            assert _leaked(json.dumps(body)) == [], f"{role} {path}"
    listing = client.get("/api/settings/llm-providers", headers={"x-test-role": "admin"}).json()
    assert provider_in(listing, "campus-gateway") is None


def test_a_row_stored_with_a_credential_in_its_endpoint_is_dropped_not_shown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A definition saved while the URL could still carry a credential is
    skipped by the catalogue, so no response, scorer environment or log line
    built on the catalogue carries it."""
    client = build_client(tmp_path)
    container = client.app.state.container
    older_release = CustomProviderSpec(
        id="campus-gateway",
        label="Campus AI Gateway",
        base_url="https://svc-user:SECRETPASS@llm.example.edu/{region}/v1?token=QSECRET#FRAGSECRET",
        region="eu",
    )
    asyncio.run(container.custom_providers.repository.upsert(older_release, updated_by="older-release"))
    container.custom_providers.invalidate("row written directly by the test")
    client.put(
        "/api/admin/settings",
        json={
            "llmTranscriptPreprocess": False,
            "llmPrimary": {"providerId": "campus-gateway", "model": "llama-3.3-70b"},
            "llmFallbacks": [],
        },
    )

    with caplog.at_level(logging.WARNING, logger="app.services.custom_provider_service"):
        for role in ("marker", "admin"):
            body = client.get("/api/settings/llm-providers", headers={"x-test-role": role}).json()
            assert provider_in(body, "campus-gateway") is None
            assert _leaked(json.dumps(body)) == [], role
        env = asyncio.run(container.llm_settings.subprocess_env())

    assert _leaked(env.get(CUSTOM_PROVIDERS_ENV_VAR, "")) == []
    skipped = [r.getMessage() for r in caplog.records if "campus-gateway" in r.getMessage()]
    assert skipped, "the skipped row is named in the log"
    assert _leaked(" ".join(skipped)) == []


def test_a_marker_still_sees_a_plain_endpoint_to_tell_providers_apart(tmp_path: Path) -> None:
    client = build_client(tmp_path)
    saved = client.post(
        "/api/admin/settings/llm-providers",
        json={**GATEWAY, "baseUrl": "https://llm.example.edu/{region}/v1", "region": "eu"},
    )
    assert saved.status_code == 201, saved.text

    connection = provider_in(
        client.get("/api/settings/llm-providers", headers={"x-test-role": "marker"}).json(),
        "campus-gateway",
    )["connection"]
    assert connection["resolvedBaseUrl"] == "https://llm.example.edu/eu/v1"
