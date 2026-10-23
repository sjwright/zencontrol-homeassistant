"""Network helpers shared by the config flow and the runtime."""

from __future__ import annotations

import ipaddress
import logging
import socket
from functools import partial

import getmac
from homeassistant.core import HomeAssistant

from .const import normalize_mac, normalize_mac_id

_LOGGER = logging.getLogger(__name__)


def is_ip_address(host: str) -> bool:
    """Return True for an IP literal (as opposed to a hostname)."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def async_lookup_mac(hass: HomeAssistant, host: str) -> str | None:
    """Resolve host and look up its MAC via ARP/neighbor discovery.

    Only works on the local link: hosts behind a router return None.
    """
    host = host.strip()
    if not host:
        return None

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
        if not infos:
            return None
        try:
            ip = ipaddress.ip_address(infos[0][4][0])
        except ValueError:
            return None

    params = {"ip": str(ip)} if ip.version == 4 else {"ip6": str(ip)}
    try:
        mac = await hass.async_add_executor_job(partial(getmac.get_mac_address, **params))
    except Exception:
        _LOGGER.debug("MAC lookup failed for %s", host, exc_info=True)
        return None

    if not mac or not normalize_mac_id(mac).strip("0"):
        return None
    return normalize_mac(mac)
