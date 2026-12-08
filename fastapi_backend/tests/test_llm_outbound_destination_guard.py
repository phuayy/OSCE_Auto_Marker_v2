"""An LLM request reaches the endpoint it was configured with, and nowhere else.

``validate_provider_endpoint`` (test_custom_provider_endpoint_guard.py) judges a
custom provider's *URL* once, when an admin saves it. The server then opens
connections for months on the strength of that one answer, so two things could
take a request somewhere the check never saw:

* an HTTP redirect — the endpoint answers 307 to loopback or the cloud metadata
  address, and the client follows it with the provider's headers and key;
* DNS rebinding — the name resolved to a public address at save and resolves
  to a blocked one when the request is made.

These tests hold the property at the only place it can hold: the connection.
No LLM transport follows a redirect (shipped vendors included — a redirect is a
misconfigured base URL, terminal for the target, never a hop to take), and a
custom provider's endpoint policy is applied to the address actually connected
to, on every request, through a proxy too.

DNS is faked at ``socket.getaddrinfo`` — the real boundary — so the tests need
no network and the proxy variables of the machine running them are cleared.
"""

from __future__ import annotations

import ast
import json
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from app.llm.base import ChatRequest, LLMConfigError, LLMError, LLMTransportError, ProviderCredentials, RequestMode
from app.llm.custom import CustomProviderSpec
from app.llm.providers.anthropic_provider import AnthropicProvider
from app.llm.providers.custom import build_custom_provider
from app.llm.providers.openai_provider import OpenAIProvider

GATEWAY_HOST = "gateway.example.test"
SECRET = "gateway-secret-token"
PUBLIC_ADDRESS = "203.0.113.10"  # TEST-NET-3: allowed by the custom-provider policy, never routable
PRIVATE_ADDRESS = "10.255.255.1"  # RFC1918: the self-hosted-vLLM case the policy must keep reachable

COMPLETION = {
    "id": "x",
    "object": "chat.completion",
    "created": 1,
    "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"ok": true}'}, "finish_reason": "stop"}],
}

PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


class _Server:
    """A loopback HTTP server that records what reached it."""

    def __init__(self, respond) -> None:
        hits: list[dict[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server's naming
                length = int(self.headers.get("content-length") or 0)
                self.rfile.read(length)
                hits.append(
                    {
                        "path": self.path,
                        "host": self.headers.get("host", ""),
                        "token": self.headers.get("x-gw-token", ""),
                    }
                )
                respond(self)

            def log_message(self, *args) -> None:
                pass

        self.hits = hits
        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_port
        threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _answer_with_completion(handler: BaseHTTPRequestHandler) -> None:
    body = json.dumps(COMPLETION).encode()
    handler.send_response(200)
    handler.send_header("content-type", "application/json")
    handler.send_header("content-length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


@pytest.fixture(autouse=True)
def _direct_network(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def target() -> Iterator[_Server]:
    """What an attacker wants reached: a loopback admin port, the metadata service."""
    server = _Server(_answer_with_completion)
    yield server
    server.close()


@pytest.fixture
def redirector(target: _Server) -> Iterator[_Server]:
    def respond(handler: BaseHTTPRequestHandler) -> None:
        handler.send_response(307)
        handler.send_header("location", f"http://127.0.0.1:{target.port}/internal-admin")
        handler.send_header("content-length", "0")
        handler.end_headers()

    server = _Server(respond)
    yield server
    server.close()


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """``GATEWAY_HOST`` resolves to whatever the test puts here, read at the
    moment of each lookup: a list of addresses, or a callable answering each
    lookup in turn — which is how a rebinding attacker's DNS behaves."""
    answers: dict[str, object] = {GATEWAY_HOST: [PUBLIC_ADDRESS]}
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        name = host.decode() if isinstance(host, bytes) else host
        if name not in answers:
            return real_getaddrinfo(host, port, family, type, proto, flags)
        answer = answers[name]
        addresses = answer() if callable(answer) else answer
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port or 0))
            for address in addresses
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return answers


def _request(timeout_seconds: float = 5.0) -> ChatRequest:
    return ChatRequest(
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=16,
        timeout_seconds=timeout_seconds,
        min_content_chars=1,
    )


def _custom(base_url: str, api_format: str = "openai"):
    spec = CustomProviderSpec.from_raw(
        {
            "id": "campus-gateway",
            "label": "Campus gateway",
            "baseUrl": base_url,
            "apiFormat": api_format,
            "extraHeaders": {"X-Gw-Token": SECRET},
        }
    )
    return build_custom_provider(spec, ProviderCredentials(api_key="sk-campus-1234"))


def _shipped(kind: str, base_url: str):
    credentials = ProviderCredentials(api_key="sk-test-1234", base_url=base_url)
    return OpenAIProvider(credentials) if kind == "openai" else AnthropicProvider(credentials)


# ---------------------------------------------------------------------------
# Redirects
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_no_llm_transport_follows_a_redirect(kind: str, redirector: _Server, target: _Server) -> None:
    """A shipped vendor's base URL comes from the operator's environment, so it
    is not address-checked (a NIM on localhost is legitimate) — but a redirect
    is still never followed, and it is terminal for the target rather than
    three retries of a request whose answer will not change."""
    provider = _shipped(kind, f"http://127.0.0.1:{redirector.port}/v1")

    with pytest.raises(LLMError) as raised:
        provider.complete(_request(), "some-model", RequestMode.PLAIN)

    assert target.hits == []
    assert len(redirector.hits) == 1
    assert isinstance(raised.value, LLMConfigError), raised.value
    assert "redirect" in raised.value.message.lower()


@pytest.mark.parametrize("api_format", ["openai", "anthropic"])
def test_a_custom_provider_never_delivers_its_headers_to_a_redirect_target(
    api_format: str, redirector: _Server, target: _Server
) -> None:
    """The audit's reproduction: the endpoint 307s to a loopback port and the
    SDK used to follow it, carrying the definition's extra headers along."""
    provider = _custom(f"http://127.0.0.1:{redirector.port}/v1", api_format)

    with pytest.raises(LLMConfigError):
        provider.complete(_request(), "some-model", RequestMode.PLAIN)

    assert target.hits == []


# ---------------------------------------------------------------------------
# The policy is applied to the address connected to, on every request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("api_format", ["openai", "anthropic"])
@pytest.mark.parametrize(
    "answer",
    [["127.0.0.1"], ["127.0.0.1", PUBLIC_ADDRESS]],
    ids=["rebound-to-loopback", "one-of-several-addresses-is-loopback"],
)
def test_an_endpoint_that_resolves_to_a_blocked_address_when_called_is_refused(
    api_format: str, answer: list[str], dns: dict[str, object], target: _Server
) -> None:
    """Saved while the name pointed at a public address; called after it was
    repointed. The save-time check cannot see this; the connection must."""
    provider = _custom(f"http://{GATEWAY_HOST}:{target.port}/v1", api_format)
    dns[GATEWAY_HOST] = answer

    with pytest.raises(LLMConfigError) as raised:
        provider.complete(_request(), "some-model", RequestMode.PLAIN)

    assert target.hits == []
    assert GATEWAY_HOST in raised.value.message


def test_the_connection_is_made_to_the_address_that_was_checked(
    dns: dict[str, object], target: _Server
) -> None:
    """Checking the name and then letting the socket resolve it again is two
    lookups, and a rebinding DNS answers them differently. The address that
    passed the policy must be the one connected to."""
    lookups = iter([[PUBLIC_ADDRESS]])
    dns[GATEWAY_HOST] = lambda: next(lookups, ["127.0.0.1"])  # first answer public, then loopback
    provider = _custom(f"http://{GATEWAY_HOST}:{target.port}/v1")

    with pytest.raises(LLMTransportError):
        provider.complete(_request(timeout_seconds=1.0), "some-model", RequestMode.PLAIN)

    assert target.hits == []


def test_a_private_network_endpoint_is_still_attempted(dns: dict[str, object], target: _Server) -> None:
    """The normal shape of a custom provider (a vLLM box on the deployment's own
    network) is a connection attempt, not a refusal — here it simply cannot
    connect, which is a retryable transport failure."""
    dns[GATEWAY_HOST] = [PRIVATE_ADDRESS]
    provider = _custom(f"http://{GATEWAY_HOST}:{target.port}/v1")

    with pytest.raises(LLMTransportError):
        provider.complete(_request(timeout_seconds=1.0), "some-model", RequestMode.PLAIN)


# ---------------------------------------------------------------------------
# Through the deployment's proxy
# ---------------------------------------------------------------------------


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Server]:
    server = _Server(_answer_with_completion)
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{server.port}")
    yield server
    server.close()


def test_a_custom_provider_still_goes_through_the_deployment_proxy(
    dns: dict[str, object], proxy: _Server
) -> None:
    """HTTP(S)_PROXY is forwarded to every scorer for networks behind a
    corporate proxy. Guarding the connection must not route around it."""
    dns[GATEWAY_HOST] = [PUBLIC_ADDRESS]
    provider = _custom(f"http://{GATEWAY_HOST}/v1")

    response = provider.complete(_request(), "some-model", RequestMode.PLAIN)

    assert response.content == '{"ok": true}'
    assert [hit["path"] for hit in proxy.hits] == [f"http://{GATEWAY_HOST}/v1/chat/completions"]


def test_a_proxied_request_to_a_blocked_address_never_reaches_the_proxy(
    dns: dict[str, object], proxy: _Server
) -> None:
    dns[GATEWAY_HOST] = ["169.254.169.254"]
    provider = _custom(f"http://{GATEWAY_HOST}/v1")

    with pytest.raises(LLMConfigError):
        provider.complete(_request(), "some-model", RequestMode.PLAIN)

    assert proxy.hits == []


# ---------------------------------------------------------------------------
# The settings screen's Test button is the same path
# ---------------------------------------------------------------------------


def test_the_settings_test_probe_refuses_an_endpoint_that_rebinds_after_it_was_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dns: dict[str, object], target: _Server
) -> None:
    from tests.test_custom_providers import build_client

    monkeypatch.setenv("LLM_MAX_ATTEMPTS_PER_MODE", "1")
    client = build_client(tmp_path)
    dns[GATEWAY_HOST] = [PUBLIC_ADDRESS]
    created = client.post(
        "/api/admin/settings/llm-providers",
        json={
            "id": "campus-gateway",
            "label": "Campus gateway",
            "baseUrl": f"http://{GATEWAY_HOST}:{target.port}/v1",
            "apiKey": "sk-campus-1234",
            "extraHeaders": {"X-Gw-Token": SECRET},
        },
    )
    assert created.status_code == 201, created.text

    dns[GATEWAY_HOST] = ["127.0.0.1"]
    probed = client.post(
        "/api/admin/settings/llm-providers/test",
        json={"providerId": "campus-gateway", "model": "some-model"},
    )

    assert probed.status_code == 200
    assert probed.json()["ok"] is False
    assert target.hits == []


# ---------------------------------------------------------------------------
# One way out
# ---------------------------------------------------------------------------

LLM_PACKAGE = Path(__file__).resolve().parents[1] / "app" / "llm"
SDK_CLIENTS = {"OpenAI", "AsyncOpenAI", "Anthropic", "AsyncAnthropic"}
HTTPX_CLIENTS = {"Client", "AsyncClient"}


def _callee(node: ast.Call) -> tuple[str, str]:
    func = node.func
    if isinstance(func, ast.Attribute):
        owner = func.value.id if isinstance(func.value, ast.Name) else ""
        return owner, func.attr
    if isinstance(func, ast.Name):
        return "", func.id
    return "", ""


def test_every_llm_http_client_is_built_by_the_provider_contract() -> None:
    """The guard lives in ``LLMProvider.http_client``. A provider that builds
    its own SDK or httpx client would bypass it silently — the request still
    succeeds — so this walks app/llm and refuses one."""
    offenders: list[str] = []
    for path in sorted(LLM_PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            owner, name = _callee(node)
            where = f"{path.relative_to(LLM_PACKAGE)}:{node.lineno}"
            if name in SDK_CLIENTS and not any(keyword.arg == "http_client" for keyword in node.keywords):
                offenders.append(f"{where} builds {name}() without http_client=")
            if owner == "httpx" and name in HTTPX_CLIENTS and path.name != "base.py":
                offenders.append(f"{where} builds httpx.{name}() outside LLMProvider.http_client")

    assert offenders == []


# ---------------------------------------------------------------------------
# Connecting to the checked address must not cost certificate verification
# ---------------------------------------------------------------------------


def _self_signed_certificate(directory: Path, hostname: str) -> tuple[Path, Path]:
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def test_an_https_endpoint_is_verified_against_its_name_not_the_address_connected_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dns: dict[str, object]
) -> None:
    """The guarded transport connects to the address it judged, so the TLS
    handshake must still name the host: SNI and certificate verification
    against ``gateway.example.test``, and ``Host`` unchanged. Otherwise every
    HTTPS custom provider would fail verification.

    Loopback is the only address a test can serve from, so this one uses a
    policy that admits it."""
    import ssl

    import httpx

    from app.core.network_guard import AddressPolicy, GuardedTransport

    cert_path, key_path = _self_signed_certificate(tmp_path, GATEWAY_HOST)
    server = _Server(_answer_with_completion)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    server._server.socket = context.wrap_socket(server._server.socket, server_side=True)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))
    dns[GATEWAY_HOST] = ["127.0.0.1"]
    try:
        transport = GuardedTransport(AddressPolicy(block_private=False, block_loopback=False))
        with httpx.Client(transport=transport, follow_redirects=False) as client:
            response = client.post(f"https://{GATEWAY_HOST}:{server.port}/v1/chat/completions", json={})
    finally:
        server.close()

    assert response.status_code == 200
    assert server.hits[0]["host"] == f"{GATEWAY_HOST}:{server.port}"
