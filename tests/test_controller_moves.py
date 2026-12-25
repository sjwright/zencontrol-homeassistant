"""Tests for following a controller to a new IP and spotting a mistyped MAC."""

from __future__ import annotations

from collections.abc import Generator
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry
from zencontrol import DiscoveredController

from custom_components.zencontrol_tpi.const import CONF_CONTROLLERS, DOMAIN, normalize_mac_id
from custom_components.zencontrol_tpi.hub import ZenHub
from custom_components.zencontrol_tpi.runtime import SharedZenRuntime, mac_mismatch_issue_id
from tests.fakes import FakeHub, FakeZenControl

MAC = "AA:BB:CC:DD:EE:01"
OLD_HOST = "10.0.0.10"
NEW_HOST = "10.0.0.77"


def _entry(hass: HomeAssistant, *, host: str = OLD_HOST, mac: str = MAC) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=normalize_mac_id(mac),
        title="House",
        version=3,
        data={
            CONF_CONTROLLERS: [
                {"host": host, "port": 5108, "mac": mac, "name": "100010", "label": "House"}
            ]
        },
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def runtime(hass: HomeAssistant) -> Generator[tuple[SharedZenRuntime, FakeZenControl]]:
    fake_zen = FakeZenControl()
    with patch("custom_components.zencontrol_tpi.runtime.zencontrol.ZenControl", return_value=fake_zen):
        yield SharedZenRuntime.async_get_or_create(hass), fake_zen


@pytest.fixture
def arp() -> Generator[AsyncMock]:
    with patch("custom_components.zencontrol_tpi.runtime.async_lookup_mac", new_callable=AsyncMock) as mock:
        yield mock


@pytest.fixture
def reload() -> Generator[MagicMock]:
    with patch("homeassistant.config_entries.ConfigEntries.async_schedule_reload") as mock:
        yield mock


def _host(entry: MockConfigEntry) -> str:
    return entry.data[CONF_CONTROLLERS][0]["host"]


async def _discover(hass: HomeAssistant, runtime: SharedZenRuntime, *, mac: str, host: str) -> None:
    await runtime._on_controller_discovered(DiscoveredController(host=host, mac=mac, port=5108))
    await hass.async_block_till_done()


async def test_detached_controller_followed_to_new_ip_when_arp_agrees(
    hass: HomeAssistant, runtime: Any, arp: AsyncMock, reload: MagicMock
) -> None:
    entry = _entry(hass)
    arp.return_value = MAC

    await _discover(hass, runtime[0], mac=MAC, host=NEW_HOST)

    arp.assert_awaited_once_with(hass, NEW_HOST)
    assert _host(entry) == NEW_HOST
    assert entry.data[CONF_CONTROLLERS][0]["name"] == "100010"  # unique_ids stay put
    reload.assert_called_once_with(entry.entry_id)


@pytest.mark.parametrize("arp_mac", [None, "AA:BB:CC:DD:EE:99"])
async def test_move_not_followed_without_arp_confirmation(
    hass: HomeAssistant, runtime: Any, arp: AsyncMock, reload: MagicMock, arp_mac: str | None
) -> None:
    """Event packets are forgeable, so they alone never redirect commands."""
    entry = _entry(hass)
    arp.return_value = arp_mac

    await _discover(hass, runtime[0], mac=MAC, host=NEW_HOST)

    assert _host(entry) == OLD_HOST
    reload.assert_not_called()


async def test_hostname_is_never_rewritten(
    hass: HomeAssistant, runtime: Any, arp: AsyncMock, reload: MagicMock
) -> None:
    entry = _entry(hass, host="zen.local")

    await _discover(hass, runtime[0], mac=MAC, host=NEW_HOST)

    arp.assert_not_awaited()
    assert _host(entry) == "zen.local"


async def test_move_check_is_throttled(hass: HomeAssistant, runtime: Any, arp: AsyncMock, reload: MagicMock) -> None:
    _entry(hass)
    arp.return_value = None

    await _discover(hass, runtime[0], mac=MAC, host=NEW_HOST)
    await _discover(hass, runtime[0], mac=MAC, host=NEW_HOST)

    assert arp.await_count == 1


async def test_attached_unreachable_controller_followed_by_event_source(
    hass: HomeAssistant, runtime: Any, arp: AsyncMock, reload: MagicMock
) -> None:
    """Attached controllers route by MAC, so only the event source shows the move."""
    entry = _entry(hass)
    rt, fake_zen = runtime
    hub = FakeHub(entry_id=entry.entry_id)
    hub.entry = entry
    hub.handle_controller_status = AsyncMock()
    ctrl = await rt.async_attach(cast(ZenHub, hub), entry.data[CONF_CONTROLLERS][0])
    arp.return_value = MAC

    fake_zen.event_sources[ctrl.name] = OLD_HOST
    await rt._on_controller_status(ctrl, "unreachable")
    await hass.async_block_till_done()
    arp.assert_not_awaited()  # Plain outage: events (if any) still come from the old host.

    fake_zen.event_sources[ctrl.name] = NEW_HOST
    await rt._on_controller_status(ctrl, "unreachable")
    await hass.async_block_till_done()

    hub.handle_controller_status.assert_awaited_with("unreachable")
    assert _host(entry) == NEW_HOST
    reload.assert_called_once_with(entry.entry_id)


async def test_configured_host_with_other_mac_raises_repair_not_discovery(
    hass: HomeAssistant, runtime: Any, arp: AsyncMock
) -> None:
    """A mistyped MAC drops every event; flag it instead of offering a 'new' controller."""
    entry = _entry(hass, mac="AA:BB:CC:DD:EE:0F")

    with patch.object(hass.config_entries.flow, "async_init", new_callable=AsyncMock) as flow_init:
        await _discover(hass, runtime[0], mac=MAC, host=OLD_HOST)

    flow_init.assert_not_awaited()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, mac_mismatch_issue_id(entry.entry_id))
    assert issue is not None
    assert issue.translation_key == "mac_mismatch"
    assert issue.translation_placeholders == {
        "controller": "House",
        "host": OLD_HOST,
        "configured_mac": "AA:BB:CC:DD:EE:0F",
        "observed_mac": MAC,
    }


async def test_unknown_host_and_mac_still_offers_discovery(hass: HomeAssistant, runtime: Any) -> None:
    _entry(hass)

    with patch.object(hass.config_entries.flow, "async_init", new_callable=AsyncMock) as flow_init:
        await _discover(hass, runtime[0], mac="AA:BB:CC:DD:EE:42", host="10.0.0.42")

    flow_init.assert_awaited_once()
    assert flow_init.await_args.kwargs["data"]["mac"] == "AA:BB:CC:DD:EE:42"


@pytest.mark.parametrize("bad_host", ["8.8.8.8", "127.0.0.1", "239.255.90.67", "0.0.0.0", "not-an-ip"])
async def test_move_rejects_non_local_candidate_ips(
    hass: HomeAssistant, runtime: Any, arp: AsyncMock, reload: MagicMock, bad_host: str
) -> None:
    entry = _entry(hass)
    arp.return_value = MAC

    await _discover(hass, runtime[0], mac=MAC, host=bad_host)

    arp.assert_not_awaited()
    assert _host(entry) == OLD_HOST
    reload.assert_not_called()


async def test_move_checks_cache_is_bounded_and_preserves_active_throttle(
    hass: HomeAssistant, runtime: Any, arp: AsyncMock
) -> None:
    from custom_components.zencontrol_tpi.runtime import MAX_MOVE_CHECKS

    _entry(hass)
    arp.return_value = None

    for i in range(MAX_MOVE_CHECKS + 10):
        await _discover(hass, runtime[0], mac=MAC, host=f"10.0.{i // 250}.{(i % 250) + 1}")

    assert len(runtime[0]._move_checks) == MAX_MOVE_CHECKS
    assert arp.await_count == MAX_MOVE_CHECKS

    # Active throttle entries must not be evicted by overflow candidates.
    await _discover(hass, runtime[0], mac=MAC, host="10.0.0.1")
    assert arp.await_count == MAX_MOVE_CHECKS


async def test_discovery_dedups_in_flight_mac_below_capacity(
    hass: HomeAssistant, runtime: Any
) -> None:
    import asyncio

    rt, fake_zen = runtime
    gate = asyncio.Event()

    async def slow_enrich(discovered: DiscoveredController) -> DiscoveredController:
        await gate.wait()
        return discovered

    fake_zen.enrich_discovered = AsyncMock(side_effect=slow_enrich)

    with patch.object(hass.config_entries.flow, "async_init", new_callable=AsyncMock) as flow_init:
        first = DiscoveredController(host="10.0.1.1", mac="AA:BB:CC:DD:00:01", port=5108)
        await rt._on_controller_discovered(first)
        await rt._on_controller_discovered(first)
        assert len(rt._pending_discovery_macs) == 1
        gate.set()
        await hass.async_block_till_done()

    assert fake_zen.enrich_discovered.await_count == 1
    assert flow_init.await_count == 1


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_discovery_ignores_non_discoverable_ip_and_caps_open_flows_with_retry(
    hass: HomeAssistant, runtime: Any
) -> None:
    from custom_components.zencontrol_tpi.runtime import MAX_PENDING_DISCOVERY_OFFERS

    rt, fake_zen = runtime

    with patch.object(hass.config_entries.flow, "async_init", new_callable=AsyncMock) as flow_init:
        await _discover(hass, rt, mac="AA:BB:CC:DD:EE:50", host="8.8.8.8")
        flow_init.assert_not_awaited()
    assert "AA:BB:CC:DD:EE:50" in fake_zen.identities.deferred_macs

    # Mid-enrichment move to a non-discoverable IP must also be rejected and deferred.
    fake_zen.enrich_discovered = AsyncMock(
        return_value=DiscoveredController(host="8.8.8.8", mac="AA:BB:CC:DD:EE:51", label=None, port=5108)
    )
    with patch.object(hass.config_entries.flow, "async_init", new_callable=AsyncMock) as flow_init:
        await _discover(hass, rt, mac="AA:BB:CC:DD:EE:51", host="10.0.2.51")
        flow_init.assert_not_awaited()
    assert "AA:BB:CC:DD:EE:51" in fake_zen.identities.deferred_macs
    fake_zen.enrich_discovered = AsyncMock(side_effect=fake_zen._enrich_discovered)

    # Use real HA discovery flows (left open at confirm_discovery) to verify
    # open confirmation flows count toward the cap and overflow MACs are deferred.
    for i in range(MAX_PENDING_DISCOVERY_OFFERS + 3):
        await _discover(hass, rt, mac=f"AA:BB:CC:DD:01:{i:02X}", host=f"10.0.2.{i + 1}")

    open_flows = hass.config_entries.flow.async_progress_by_handler(
        DOMAIN,
        include_uninitialized=True,
        match_context={"source": "discovery"},
    )
    assert len(open_flows) == MAX_PENDING_DISCOVERY_OFFERS
    overflow_mac = f"AA:BB:CC:DD:01:{MAX_PENDING_DISCOVERY_OFFERS:02X}"
    assert overflow_mac in fake_zen.identities.deferred_macs

    # Dismissing one open flow frees a slot so the previously deferred MAC is offered.
    hass.config_entries.flow.async_abort(open_flows[0]["flow_id"])
    await _discover(hass, rt, mac=overflow_mac, host="10.0.2.99")
    open_after = hass.config_entries.flow.async_progress_by_handler(
        DOMAIN,
        include_uninitialized=True,
        match_context={"source": "discovery"},
    )
    assert len(open_after) == MAX_PENDING_DISCOVERY_OFFERS
    open_unique_ids = {f["context"]["unique_id"] for f in open_after}
    assert normalize_mac_id(overflow_mac) in open_unique_ids


async def test_runtime_close_cancels_in_flight_discovery_offers(
    hass: HomeAssistant, runtime: Any
) -> None:
    import asyncio

    rt, fake_zen = runtime
    started = asyncio.Event()
    gate = asyncio.Event()

    async def slow_enrich(discovered: DiscoveredController) -> DiscoveredController:
        started.set()
        await gate.wait()
        return discovered

    fake_zen.enrich_discovered = AsyncMock(side_effect=slow_enrich)

    with patch.object(hass.config_entries.flow, "async_init", new_callable=AsyncMock) as flow_init:
        await rt._on_controller_discovered(
            DiscoveredController(host="10.0.3.1", mac="AA:BB:CC:DD:03:01", port=5108)
        )
        await started.wait()
        await rt.async_close()
        gate.set()
        await hass.async_block_till_done()

    flow_init.assert_not_awaited()
    assert rt._pending_discovery_macs == set()
    assert rt._discovery_tasks == set()
