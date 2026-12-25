"""Tests for network helpers and pinned manifest dependencies."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.zencontrol_tpi.network import (
    _MAX_ARP_CANDIDATES,
    async_lookup_mac,
    is_discoverable_ip,
    is_local_ip,
)


@pytest.mark.parametrize(
    ("host", "local", "discoverable"),
    [
        ("10.0.0.1", True, True),
        ("192.168.1.50", True, True),
        ("172.16.0.5", True, True),
        ("100.64.0.1", True, True),
        ("169.254.1.10", True, True),
        ("fd00::1", True, True),
        ("fe80::1", False, True),  # link-local IPv6 is ambiguous for getmac without scope
        ("127.0.0.1", False, True),
        ("::1", False, True),
        ("8.8.8.8", False, False),
        ("239.255.90.67", False, False),
        ("0.0.0.0", False, False),
        ("255.255.255.255", False, False),
        ("not-an-ip", False, False),
    ],
)
def test_ip_classification(host: str, local: bool, discoverable: bool) -> None:
    assert is_local_ip(host) is local
    assert is_discoverable_ip(host) is discoverable


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["8.8.8.8", "127.0.0.1", "fe80::1", "239.255.90.67", "0.0.0.0"])
async def test_async_lookup_mac_skips_non_local_ips(hass: HomeAssistant, host: str) -> None:
    with patch("custom_components.zencontrol_tpi.network.getmac.get_mac_address") as get_mac:
        assert await async_lookup_mac(hass, host) is None
        get_mac.assert_not_called()


@pytest.mark.asyncio
async def test_async_lookup_mac_skips_hostname_with_only_global_addresses(hass: HomeAssistant) -> None:
    addrinfos = [
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("8.8.8.8", 0)),
        (socket.AF_INET6, socket.SOCK_DGRAM, 0, "", ("2001:4860:4860::8888", 0, 0, 0)),
    ]
    with (
        patch("custom_components.zencontrol_tpi.network.socket.getaddrinfo", return_value=addrinfos),
        patch("custom_components.zencontrol_tpi.network.getmac.get_mac_address") as get_mac,
    ):
        assert await async_lookup_mac(hass, "public.example") is None
        get_mac.assert_not_called()


@pytest.mark.asyncio
async def test_async_lookup_mac_prefers_ipv4_dedups_and_falls_through_on_errors(
    hass: HomeAssistant,
) -> None:
    addrinfos = [
        (socket.AF_INET6, socket.SOCK_DGRAM, 0, "", ("2001:4860:4860::8888", 0, 0, 0)),  # global - skipped
        (socket.AF_INET6, socket.SOCK_DGRAM, 0, "", ("fe80::1%en0", 0, 0, 0)),  # link-local v6 - skipped
        (socket.AF_INET6, socket.SOCK_DGRAM, 0, "", ("fd00::1", 0, 0, 0)),
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("10.0.0.10", 0)),
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("10.0.0.10", 0)),  # duplicate
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", ("10.0.0.11", 0)),
    ]
    calls: list[dict[str, str]] = []

    def fake_get_mac(**kwargs: str) -> str | None:
        calls.append(kwargs)
        if kwargs == {"ip": "10.0.0.10"}:
            raise OSError("arp failed")
        if kwargs == {"ip": "10.0.0.11"}:
            return "00:00:00:00:00:00"
        if kwargs == {"ip6": "fd00::1"}:
            return "aa-bb-cc-dd-ee-ff"
        return None

    with (
        patch("custom_components.zencontrol_tpi.network.socket.getaddrinfo", return_value=addrinfos),
        patch("custom_components.zencontrol_tpi.network.getmac.get_mac_address", side_effect=fake_get_mac),
    ):
        mac = await async_lookup_mac(hass, "ctrl.local")

    assert mac == "AA:BB:CC:DD:EE:FF"
    assert calls == [{"ip": "10.0.0.10"}, {"ip": "10.0.0.11"}, {"ip6": "fd00::1"}]


@pytest.mark.asyncio
async def test_async_lookup_mac_caps_candidate_probes(hass: HomeAssistant) -> None:
    addrinfos = [
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", (f"10.0.0.{i + 1}", 0))
        for i in range(_MAX_ARP_CANDIDATES + 5)
    ]
    with (
        patch("custom_components.zencontrol_tpi.network.socket.getaddrinfo", return_value=addrinfos),
        patch("custom_components.zencontrol_tpi.network.getmac.get_mac_address", return_value=None) as get_mac,
    ):
        assert await async_lookup_mac(hass, "many.local") is None
        assert get_mac.call_count == _MAX_ARP_CANDIDATES


def test_manifest_requirements_are_pinned() -> None:
    manifest_path = Path(__file__).resolve().parents[1] / "custom_components" / "zencontrol_tpi" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    requirements: list[str] = manifest["requirements"]
    assert requirements == ["zencontrol-python==3.2.1", "getmac==0.9.5"]
    assert manifest["version"] == "3.2.1"
