"""Tests that setup requires a ready controller before discovery/events."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import ConfigEntryNotReady
from zencontrol.exceptions import ZenTimeoutError

from custom_components.zencontrol_tpi.const import (
    CONTROLLER_STATUS_ONLINE,
    CONTROLLER_STATUS_STARTING,
    CONTROLLER_STATUS_UNREACHABLE,
)
from custom_components.zencontrol_tpi.hub import ZenHub


def _hub_with_controller(ready_sequence: list[bool | None]) -> ZenHub:
    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "entry-1"

    with patch.object(ZenHub, "__init__", lambda self, *a, **k: None):
        hub = ZenHub.__new__(ZenHub)

    hub.hass = hass
    hub.entry = entry
    hub.runtime = MagicMock()
    hub.runtime.started = False
    hub.runtime.listener_up = True
    hub.runtime.async_ensure_started = AsyncMock()
    hub.runtime.async_configure_controller_events = AsyncMock()
    hub._stopping = False
    hub._controller_status = CONTROLLER_STATUS_UNREACHABLE
    hub._status_entity = None
    hub._discovery_complete = False
    hub._discovery_notified = False
    hub._setup_complete = False
    hub._discovery_callbacks = []
    hub._entities = {}
    hub.sync_device_assignments = MagicMock()
    hub._discover_entities = AsyncMock()
    hub._refresh_light_states = AsyncMock()
    hub._notify_discovery_complete = AsyncMock()
    hub._async_notify_discovery_best_effort = AsyncMock()

    calls = {"n": 0}

    async def is_ready(_ctrl: object = None) -> bool | None:
        i = min(calls["n"], len(ready_sequence) - 1)
        calls["n"] += 1
        return ready_sequence[i]

    ctrl = MagicMock()
    ctrl.label = "House"
    ctrl.host = "10.0.0.1"
    ctrl.version = "1.0"
    ctrl.interview = AsyncMock()
    hub.controller = ctrl
    hub.runtime.zen = MagicMock()
    hub.runtime.zen.commands.query_controller_startup_complete = AsyncMock(side_effect=is_ready)
    return hub


@pytest.mark.asyncio
async def test_ready_controller_is_interviewed_but_not_yet_online() -> None:
    hub = _hub_with_controller([True])
    await hub._check_controller_ready()
    hub.controller.interview.assert_awaited_once()
    # Online is deferred until async_start finishes listener/event setup.
    assert hub.controller_status == CONTROLLER_STATUS_STARTING
    assert hub.available is False


@pytest.mark.asyncio
async def test_booting_controller_raises_not_ready_without_waiting() -> None:
    """Setup must not poll a booting controller: that would block HA bootstrap."""
    hub = _hub_with_controller([False, True])
    with pytest.raises(ConfigEntryNotReady, match="still starting"):
        await hub._check_controller_ready()
    assert hub.zen.commands.query_controller_startup_complete.await_count == 1
    assert hub.controller_status == CONTROLLER_STATUS_STARTING
    hub.controller.interview.assert_not_awaited()


@pytest.mark.asyncio
async def test_wait_marks_starting_then_unreachable() -> None:
    hub = _hub_with_controller([None])
    with pytest.raises(ConfigEntryNotReady, match="Cannot reach"):
        await hub._check_controller_ready()
    assert hub.controller_status == CONTROLLER_STATUS_UNREACHABLE
    assert hub.available is False
    hub.controller.interview.assert_not_awaited()


@pytest.mark.asyncio
async def test_entities_unavailable_while_starting() -> None:
    hub = _hub_with_controller([False, True])
    with patch(
        "custom_components.zencontrol_tpi.discovery.CONTROLLER_READY_POLL_INTERVAL",
        0,
    ):
        # Drive one not-ready poll by interrupting after status flips.
        async def ready_then_stop(_ctrl: object = None) -> bool | None:
            hub.set_controller_status(CONTROLLER_STATUS_STARTING)
            assert hub.available is False
            assert hub.is_controller_available(hub.controller) is False
            return True

        hub.runtime.zen.commands.query_controller_startup_complete = AsyncMock(
            side_effect=ready_then_stop
        )
        await hub._check_controller_ready()
    assert hub.controller_status == CONTROLLER_STATUS_STARTING
    assert hub.available is False


@pytest.mark.asyncio
async def test_async_start_enables_events_only_after_ready_when_runtime_up() -> None:
    hub = _hub_with_controller([True])
    hub.runtime.started = True
    hub._check_controller_ready = AsyncMock()

    await hub.async_start()

    hub._check_controller_ready.assert_awaited_once()
    hub.runtime.async_ensure_started.assert_awaited_once()
    hub.runtime.async_configure_controller_events.assert_awaited_once_with(hub.controller)
    assert hub.controller_status == CONTROLLER_STATUS_ONLINE


@pytest.mark.asyncio
async def test_async_start_configures_events_even_on_first_start() -> None:
    """Another entry may be mid zen.start() with only its own controllers bound."""
    hub = _hub_with_controller([True])
    hub.runtime.started = False
    hub._check_controller_ready = AsyncMock()

    await hub.async_start()

    hub.runtime.async_ensure_started.assert_awaited_once()
    hub.runtime.async_configure_controller_events.assert_awaited_once_with(hub.controller)
    assert hub.controller_status == CONTROLLER_STATUS_ONLINE


@pytest.mark.asyncio
async def test_listener_connect_marks_unreachable_on_zen_timeout() -> None:
    """A controller that does not answer on listener reconnect becomes unreachable."""
    hub = _hub_with_controller([True])
    hub._setup_complete = True
    hub._controller_status = CONTROLLER_STATUS_ONLINE
    hub.runtime.zen.commands.query_controller_startup_complete = AsyncMock(
        side_effect=ZenTimeoutError("no reply")
    )

    await hub.handle_listener_connect()

    assert hub.controller_status == CONTROLLER_STATUS_UNREACHABLE
