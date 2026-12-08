"""A custom provider's base URL is public shape, so it can never carry a credential.

Every signed-in marker reads ``GET /api/settings/llm-providers`` to pick a
routing target, and a custom provider's ``baseUrl`` / ``resolvedBaseUrl`` (and
the descriptor's ``defaultBaseUrl`` and fallback description, both built from
it) ride along in that answer, in the scoring subprocess's environment and in
the save log line. The fields that may legitimately carry a second credential
are ``extraHeaders`` / ``extraQuery`` / ``extraBody``, which a marker never
gets back (``redact_connection_secrets``). A user name, password or query
string pasted into the URL would bypass all of that, so the definition that
would hold one is refused at the one boundary every definition passes through
(``CustomProviderSpec.from_raw``), and a row an older release stored is
dropped from the catalogue rather than shown.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from app.llm.custom import CustomProviderError, CustomProviderSpec
from tests.test_custom_providers import (  # noqa: F401 - autouse fixtures apply here too
    GATEWAY,
    _fake_endpoint_dns,
    _no_ambient_vendor_keys,
    build_client,
    provider_in,
)

SECRETS = ("SECRETPASS", "QSECRET")

CREDENTIAL_BEARING_ENDPOINTS = {
    "user name and password": {"baseUrl": "https://svc-user:SECRETPASS@llm.example.edu/v1"},
    "user name only": {"baseUrl": "https://SECRETPASS@llm.example.edu/v1"},
    "token in the query string": {"baseUrl": "https://llm.example.edu/v1?token=QSECRET"},
    "both at once": {
        "baseUrl": "https://svc-user:SECRETPASS@llm.example.edu/{region}/v1?token=QSECRET",
        "region": "eu",
    },
    # The placeholders are substituted into the URL that is actually called,
    # so a value that turns the resolved URL into one with a login is the same
    # credential in the same public place.
    "login smuggled in through a placeholder": {
        "baseUrl": "https://{accountId}.example.edu/v1",
        "accountId": "svc-user:SECRETPASS@llm",
    },
}


def _leaked(payload: object) -> list[str]:
    body = json.dumps(payload)
    return [secret for secret in SECRETS if secret in body]


@pytest.mark.parametrize(
    "endpoint", list(CREDENTIAL_BEARING_ENDPOINTS.values()), ids=list(CREDENTIAL_BEARING_ENDPOINTS)
)
def test_an_endpoint_that_would_carry_a_credential_is_refused_without_echoing_it(
    endpoint: dict,
) -> None:
    """Refused at the boundary, and the refusal itself does not repeat the
    secret: the same message is what the catalogue logs when it skips a stored
    row that breaks the rule."""
    with pytest.raises(CustomProviderError) as error:
        CustomProviderSpec.from_raw({**GATEWAY, **endpoint})

    message = str(error.value)
    assert "base URL" in message
    assert _leaked(message) == []


@pytest.mark.parametrize(
    "endpoint",
    [
        {"baseUrl": "https://llm.example.edu/v1"},
        # Azure's shape: the region is a placeholder, the version a query
        # parameter of its own field rather than part of the URL.
        {
            "baseUrl": "https://{region}.openai.azure.com/openai/v1",
            "region": "eu-west",
            "apiVersion": "2024-10-21",
            "apiVersionQueryParam": "api-version",
        },
        # An '@' in the path is not a login.
        {"baseUrl": "https://llm.example.edu/accounts/@team/v1"},
    ],
    ids=["plain", "azure-shaped", "at-sign-in-path"],
)
def test_an_endpoint_with_no_credential_in_it_is_still_accepted(endpoint: dict) -> None:
    spec = CustomProviderSpec.from_raw({**GATEWAY, **endpoint})
    assert spec.resolved_base_url().startswith("https://")


def test_the_documentation_link_cannot_carry_a_login_either() -> None:
    """``documentationUrl`` reaches every marker beside the endpoint. A link a
    person opens may keep its query string and anchor; a user name and
    password have no place in it."""
    with pytest.raises(CustomProviderError) as error:
        CustomProviderSpec.from_raw(
            {**GATEWAY, "documentationUrl": "https://svc-user:SECRETPASS@docs.example.edu/llm"}
        )
    assert "documentation URL" in str(error.value)
    assert _leaked(str(error.value)) == []

    spec = CustomProviderSpec.from_raw(
        {**GATEWAY, "documentationUrl": "https://docs.example.edu/llm?tab=keys#setup"}
    )
    assert spec.documentation_url == "https://docs.example.edu/llm?tab=keys#setup"


@pytest.mark.parametrize(
    "endpoint", list(CREDENTIAL_BEARING_ENDPOINTS.values()), ids=list(CREDENTIAL_BEARING_ENDPOINTS)
)
def test_a_marker_never_reads_a_credential_an_admin_put_in_the_endpoint(
    tmp_path: Path, endpoint: dict
) -> None:
    """The finding end to end: an admin saves a definition with a login or a
    token in its URL, then a marker reads the provider catalogue and the
    settings document."""
    client = build_client(tmp_path)

    saved = client.post("/api/admin/settings/llm-providers", json={**GATEWAY, **endpoint})

    assert saved.status_code == 422, "the definition was stored"
    assert _leaked(saved.json()) == []
    for path in ("/api/settings/llm-providers", "/api/settings"):
        for role in ("marker", "admin"):
            body = client.get(path, headers={"x-test-role": role}).json()
            assert _leaked(body) == [], f"{role} read a credential from {path}"
    catalogue = client.get("/api/settings/llm-providers", headers={"x-test-role": "marker"}).json()
    assert provider_in(catalogue, GATEWAY["id"]) is None


def test_a_row_stored_with_a_credential_in_its_endpoint_is_dropped_not_shown(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A release that predates the rule could have stored such a row. The
    catalogue skips a row that no longer parses (CustomProviderService
    ._load_specs), so it reaches neither a marker's read, the routing, nor a
    scorer's environment — and the warning that says so names the provider
    without repeating the credential."""
    client = build_client(tmp_path)
    container = client.app.state.container
    legacy = CustomProviderSpec(
        id=GATEWAY["id"],
        label=GATEWAY["label"],
        base_url="https://svc-user:SECRETPASS@llm.example.edu/v1?token=QSECRET",
    )
    asyncio.run(container.custom_providers.repository.upsert(legacy, updated_by="old-release"))
    container.custom_providers.invalidate("row written by an older release")

    with caplog.at_level(logging.WARNING, logger="app.services.custom_provider_service"):
        marker_view = client.get(
            "/api/settings/llm-providers", headers={"x-test-role": "marker"}
        ).json()
    env = asyncio.run(container.llm_settings.subprocess_env())

    assert _leaked(marker_view) == []
    assert provider_in(marker_view, GATEWAY["id"]) is None
    assert _leaked(env) == []
    skipped = [record.getMessage() for record in caplog.records if GATEWAY["id"] in record.getMessage()]
    assert skipped, "the skipped row should be named in a warning"
    assert _leaked(skipped) == []
