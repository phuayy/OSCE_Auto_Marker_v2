"""Which addresses a webhook may reach: the public unicast range and nothing else.

``ipaddress`` calls carrier-grade NAT space (100.64.0.0/10, where some clouds
keep their metadata service) neither private nor global, so a guard asking only
"is it private?" let a webhook through to it.
"""

from __future__ import annotations

import ipaddress
import random

import pytest

from app.core.webhook_url import _is_blocked_address
from app.llm.custom import ENDPOINT_ADDRESS_POLICY


NOT_PUBLIC = [
    "100.64.0.0", "100.64.0.1", "100.100.100.200", "100.127.255.255",
    "10.0.0.5", "172.16.0.1", "192.168.1.1", "127.0.0.1", "169.254.169.254", "0.0.0.0",
    "192.0.0.192", "198.18.0.1", "198.19.255.255", "224.0.0.1", "239.255.255.255", "255.255.255.255",
    "::1", "::", "fd00:ec2::254", "fe80::1", "fec0::1", "ff02::1",
    # The same places written as IPv6.
    "::ffff:100.100.100.200", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
    "64:ff9b::a9fe:a9fe", "64:ff9b::6440:1", "2002:7f00:1::", "2002:6440:1::",
]
PUBLIC = [
    "8.8.8.8", "1.1.1.1", "100.63.255.255", "100.128.0.0", "198.17.255.255", "198.20.0.0",
    "::ffff:8.8.8.8", "2606:4700:4700::1111", "2a00:1450:4009::200e",
]


@pytest.mark.parametrize("address", NOT_PUBLIC)
def test_a_webhook_is_refused_outside_the_public_range(address) -> None:
    assert _is_blocked_address(address)


@pytest.mark.parametrize("address", PUBLIC)
def test_a_webhook_reaches_ordinary_public_addresses(address) -> None:
    assert not _is_blocked_address(address)


def test_the_guard_agrees_with_the_registry_over_random_addresses() -> None:
    rng = random.Random(8)
    for _ in range(20_000):
        address = ipaddress.IPv4Address(rng.getrandbits(32))
        assert _is_blocked_address(str(address)) == (not address.is_global or address.is_multicast), address


@pytest.mark.parametrize("address", ["100.64.0.1", "::ffff:100.64.0.1", "10.0.0.5", "198.18.0.1", "fec0::1"])
def test_a_custom_provider_still_reaches_its_own_network(address) -> None:
    assert not ENDPOINT_ADDRESS_POLICY.is_blocked(address)
