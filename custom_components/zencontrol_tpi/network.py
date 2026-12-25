"""Network helpers shared by the config flow and the runtime."""

from __future__ import annotations

import ipaddress
import logging
import socket
from functools import partial
from typing import Any

import getmac
from homeassistant.core import HomeAssistant

from .const import normalize_mac, normalize_mac_id

_LOGGER = logging.getLogger(__name__)

# Cap getmac subprocess probes per lookup on multi-homed / multi-record hostnames.
_MAX_ARP_CANDIDATES = 8


def _is_local_unicast(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True for a non-global, unicast, non-loopback address usable with ARP/NDP.

    Link-local IPv6 addresses (fe80::/10) are excluded because their scope/interface
    cannot be passed to getmac unambiguously across multi-interface hosts.
    """
    if ip.version == 6 and ip.is_link_local:
        return False
    return not (
        ip.is_global
        or ip.is_loopback
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    )


def is_ip_address(host: str) -> bool:
    """Return True for an IP literal (as opposed to a hostname)."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def is_local_ip(host: str) -> bool:
    """Return True for a local-network unicast IP literal (usable for ARP/moves)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return _is_local_unicast(ip)


def is_discoverable_ip(host: str) -> bool:
    """Return True for an IP literal safe to probe for discovery (local or loopback)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    return not (
        ip.is_global
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
    )


def _local_candidates_from_addrinfo(
    infos: list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[Any, ...]]],
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Deduplicate local unicast IPs from getaddrinfo, preferring IPv4 (TPI is IPv4)."""
    ipv4: list[ipaddress.IPv4Address] = []
    ipv6: list[ipaddress.IPv6Address] = []
    seen: set[str] = set()
    for info in infos:
        raw_addr = info[4][0]
        if not isinstance(raw_addr, str):
            continue
        try:
            ip = ipaddress.ip_address(raw_addr)
        except ValueError:
            continue
        if not _is_local_unicast(ip):
            continue
        key = str(ip).split("%", 1)[0]
        if key in seen:
            continue
        seen.add(key)
        if isinstance(ip, ipaddress.IPv4Address):
            ipv4.append(ip)
        else:
            ipv6.append(ip)
    return [*ipv4, *ipv6][:_MAX_ARP_CANDIDATES]


async def async_lookup_mac(hass: HomeAssistant, host: str) -> str | None:
    """Resolve host and look up its MAC via ARP/neighbor discovery.

    Only probes local/private unicast addresses (excluding link-local IPv6) and
    only works on the local link (hosts behind a router return None). ARP/neighbor
    resolution is a best-effort heuristic, not cryptographic authentication.
    """
    host = host.strip()
    if not host:
        return None

    candidates: list[ipaddress.IPv4Address | ipaddress.IPv6Address]
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = await hass.async_add_executor_job(
                socket.getaddrinfo,
                host,
                None,
                socket.AF_UNSPEC,
                socket.SOCK_DGRAM,
            )
        except OSError:
            _LOGGER.debug("Could not resolve host %s for MAC lookup", host)
            return None
        candidates = _local_candidates_from_addrinfo(infos)
    else:
        if _is_local_unicast(ip):
            candidates = [ip]
        else:
            _LOGGER.debug("Skipping MAC lookup for non-local IP %s", host)
            return None

    for candidate in candidates:
        addr_str = str(candidate).split("%", 1)[0]
        params = {"ip": addr_str} if candidate.version == 4 else {"ip6": addr_str}
        try:
            mac = await hass.async_add_executor_job(partial(getmac.get_mac_address, **params))
        except Exception:
            _LOGGER.debug("MAC lookup failed for %s (%s)", host, addr_str, exc_info=True)
            continue

        if mac and normalize_mac_id(mac).strip("0"):
            return normalize_mac(mac)

    return None
