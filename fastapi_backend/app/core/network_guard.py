"""Shared address-classification core for outbound-URL SSRF guards.

Two call sites decide whether *this server* should make an outbound request to
an operator-supplied URL: a webhook subscription
(:mod:`app.core.webhook_url`) and a custom LLM provider's endpoint
(:mod:`app.llm.custom`). Both need the same underlying question answered —
does this host resolve to an address outside the range the caller is willing
to reach — but they differ on which address classes count as "outside":

* A webhook always points at something external to this deployment (a
  third-party system, a script someone runs elsewhere), so every non-public
  address class is refused.
* A custom LLM provider routinely points at this deployment's own network on
  purpose — a self-hosted vLLM box, a departmental gateway — so private
  (RFC1918) space has to stay reachable, while loopback, link-local (the cloud
  metadata address included), multicast, reserved and unspecified addresses
  still have no legitimate inference-endpoint use.

This module holds the one implementation of "resolve and classify an address";
each caller supplies its own :class:`AddressPolicy` and writes its own error
type and message. A save-time check judges a URL once; :class:`GuardedTransport`
applies the same policy to every connection an httpx client actually opens.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import urllib.request
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class AddressPolicy:
    """Which non-public IP address classes a guard refuses to reach.

    ``block_private`` covers everything that is not globally routable, not only
    RFC1918; a policy without it still refuses the classes named below it.
    """

    block_private: bool = True
    block_loopback: bool = True
    block_link_local: bool = True
    block_multicast: bool = True
    block_reserved: bool = True
    block_unspecified: bool = True

    def is_blocked(self, address: str) -> bool:
        """Whether the literal ``address`` falls in a class this policy refuses.

        A value that does not parse as an IP address (a bare hostname reaching
        this before DNS resolution) is never blocked here — that is
        :func:`resolve_hostname`'s job, not this one's.
        """
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            return False
        return bool(
            # Not ``is_private``: carrier-grade NAT (100.64.0.0/10) is neither
            # private nor global. Site-local IPv6 is reported as global.
            (self.block_private and (not parsed.is_global or getattr(parsed, "is_site_local", False)))
            or (self.block_loopback and parsed.is_loopback)
            or (self.block_link_local and parsed.is_link_local)
            or (self.block_multicast and parsed.is_multicast)
            or (self.block_reserved and parsed.is_reserved)
            or (self.block_unspecified and parsed.is_unspecified)
        )


async def resolve_hostname(host: str) -> list[str]:
    """Every address ``host`` resolves to, or ``[]`` when resolution fails.

    All of them are checked by callers, not just the first: a hostname that
    resolves to one public and one blocked address must still be refused.
    In the resolver's own order, so a connection made from this list tries
    addresses in the order the system prefers.

    A coroutine because ``getaddrinfo`` blocks for as long as the system
    resolver takes, seconds when a DNS server is slow or unreachable. The
    lookup runs on a worker thread, so the event loop keeps serving HTTP, the
    change feed and job heartbeats meanwhile.
    """
    return await asyncio.to_thread(_resolve_blocking, host)


def _resolve_blocking(host: str) -> list[str]:
    """:func:`resolve_hostname` on the calling thread. Only for code that is
    already synchronous and off the event loop."""
    try:
        return list(dict.fromkeys(info[4][0] for info in socket.getaddrinfo(host, None)))
    except OSError:
        return []


class RefusedDestinationError(Exception):
    """A request's destination is an address the policy refuses. Raised before
    a connection is opened, so nothing — headers, key, body — was sent."""

    def __init__(self, host: str, address: str) -> None:
        super().__init__(
            f"Refused to connect to '{host}': it resolves to {address}, an address this server "
            "will not call (loopback, link-local, or another reserved range)."
        )
        self.host = host
        self.address = address


class GuardedTransport(httpx.BaseTransport):
    """An httpx transport that applies an :class:`AddressPolicy` to the address
    each request is actually sent to.

    The host is resolved here, every address is judged, and a direct
    connection is made to the address that was judged — the URL's host is
    swapped for it, with ``Host`` and the TLS server name kept as the
    original name. That replaces the lookup the socket would have made, so
    there is no second answer for a rebinding DNS to change.

    Behind a proxy (``HTTP_PROXY``/``HTTPS_PROXY``/``ALL_PROXY``, minus
    ``NO_PROXY``, read the way urllib reads them) the proxy makes the
    connection and resolves the name itself; the name is judged here first,
    which leaves the same two-lookup gap the webhook guard documents.
    Passing a transport to ``httpx.Client`` turns off httpx's own proxy
    handling, which is why it is repeated here.
    """

    def __init__(self, policy: AddressPolicy) -> None:
        self._policy = policy
        self._direct = httpx.HTTPTransport()
        self._proxied: dict[str, httpx.HTTPTransport] = {}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        # A sync httpx request runs in a scorer subprocess, or on a worker thread
        # for the settings Test probe (LLMSettingsService.test_target), never on
        # the event loop.
        addresses = _resolve_blocking(host)
        if not addresses:
            raise httpx.ConnectError(f"Could not resolve '{host}'.", request=request)
        for address in addresses:
            if self._policy.is_blocked(address):
                raise RefusedDestinationError(host, address)
        proxy = _environment_proxy(request.url)
        if proxy is not None:
            transport = self._proxied.get(proxy)
            if transport is None:
                transport = self._proxied[proxy] = httpx.HTTPTransport(proxy=proxy)
            return transport.handle_request(request)
        failure: httpx.ConnectError | None = None
        for address in addresses:
            try:
                return self._direct.handle_request(_pinned(request, address))
            except httpx.ConnectError as error:
                failure = error
        assert failure is not None
        raise failure

    def close(self) -> None:
        self._direct.close()
        for transport in self._proxied.values():
            transport.close()


def _pinned(request: httpx.Request, address: str) -> httpx.Request:
    """``request`` sent to ``address``, still naming its host in ``Host`` and SNI."""
    extensions = dict(request.extensions)
    if request.url.scheme == "https":
        extensions.setdefault("sni_hostname", request.url.host)
    return httpx.Request(
        request.method,
        request.url.copy_with(host=address),
        headers=request.headers,
        stream=request.stream,
        extensions=extensions,
    )


def _environment_proxy(url: httpx.URL) -> str | None:
    """The proxy the environment names for ``url``, read the way urllib reads it.
    ``NO_PROXY`` is matched by urllib, which differs slightly from httpx (no CIDR
    entries); the difference is accepted rather than reimplemented."""
    if urllib.request.proxy_bypass(url.host):
        return None
    proxies = urllib.request.getproxies()
    return proxies.get(url.scheme) or proxies.get("all") or None


__all__ = ["AddressPolicy", "GuardedTransport", "RefusedDestinationError", "resolve_hostname"]
