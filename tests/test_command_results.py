"""Tests for controller replies, group colour modes, and state derived from them."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.light import ColorMode, valid_supported_color_modes
from homeassistant.exceptions import HomeAssistantError

from custom_components.zencontrol_tpi.binary_sensor import ZenMotionSensorEntity
from custom_components.zencontrol_tpi.const import SCENE_NONE, SCENE_OFF
from custom_components.zencontrol_tpi.entity import ensure_command_accepted
from custom_components.zencontrol_tpi.hub import ZenHub
from custom_components.zencontrol_tpi.light import ZenGroupEntity
from custom_components.zencontrol_tpi.rate_limiter import RateLimiter
from custom_components.zencontrol_tpi.scene import ZenGroupSceneEntity
from custom_components.zencontrol_tpi.select import (
    ZenGroupSceneSelectEntity,
    ZenProfileSelectEntity,
)
from custom_components.zencontrol_tpi.switch import ZenSystemVariableSwitchEntity

CTRL = SimpleNamespace(name="zen1", label="House", mac="AA:BB:CC:DD:EE:FF")


def _hub() -> MagicMock:
    hub = MagicMock()
    hub.device_info_for.return_value = {"identifiers": {("zencontrol_tpi", "x")}}
    return hub


def _group(*, level: int | None = None, scene: int | None = None, lights: list[Any] | None = None) -> Any:
    labels: list[str | None] = ["Relax", None, "Bright"]
    return SimpleNamespace(
        address=SimpleNamespace(ctrl=CTRL, number=4, entity_id_string=lambda: "group4"),
        label="Kitchen",
        level=level,
        scene=scene,
        colour=None,
        lights=lights or [],
        get_scene_labels=lambda exclude_none=False: [x for x in labels if x] if exclude_none else labels,
        get_scene_label_from_number=lambda number: labels[number],
        set_scene=AsyncMock(return_value=None),
        off=AsyncMock(return_value=None),
    )


def test_ensure_command_accepted_only_rejects_error_replies() -> None:
    # DALI control commands reply NO_ANSWER (False) on success.
    ensure_command_accepted("turn on light", True)
    ensure_command_accepted("turn on light", False)
    with pytest.raises(HomeAssistantError) as exc_info:
        ensure_command_accepted("turn on light", None)
    assert exc_info.value.translation_key == "command_rejected"
    assert exc_info.value.translation_placeholders == {"action": "turn on light"}


@pytest.mark.parametrize(
    ("member_features", "expected"),
    [
        # Relay-only plus dimmable member: HA forbids ONOFF alongside BRIGHTNESS.
        ([{}, {"brightness": True}], {ColorMode.BRIGHTNESS}),
        ([{}, {"brightness": True, "temperature": True}], {ColorMode.COLOR_TEMP}),
        ([{"brightness": True}, {"brightness": True, "RGB": True}], {ColorMode.RGB}),
        ([{}, {}], {ColorMode.ONOFF}),
    ],
)
def test_group_colour_modes_are_valid_for_mixed_members(
    member_features: list[dict[str, bool]], expected: set[ColorMode]
) -> None:
    group = SimpleNamespace(lights=[SimpleNamespace(features=f) for f in member_features])
    modes = ZenGroupEntity._build_group_modes(group)  # type: ignore[arg-type]
    assert modes == expected
    valid_supported_color_modes(modes)


@pytest.mark.asyncio
async def test_rejected_scene_recall_raises() -> None:
    entity = ZenGroupSceneEntity(_hub(), _group(), 0, "Relax")
    with pytest.raises(HomeAssistantError) as exc_info:
        await entity.async_activate()
    assert exc_info.value.translation_key == "command_rejected"


@pytest.mark.asyncio
async def test_rejected_switch_keeps_previous_state() -> None:
    sv = SimpleNamespace(ctrl=CTRL, id=3, label="Garage switch", value=0, set_value=AsyncMock(return_value=None))
    entity = ZenSystemVariableSwitchEntity(_hub(), sv)  # type: ignore[arg-type]
    with pytest.raises(HomeAssistantError):
        await entity.async_turn_on()
    assert entity.is_on is False


@pytest.mark.asyncio
async def test_rejected_profile_change_keeps_current_option() -> None:
    day = SimpleNamespace(label="Day", select=AsyncMock(return_value=True))
    night = SimpleNamespace(label="Night", select=AsyncMock(return_value=False))
    ctrl = SimpleNamespace(name="zen1", label="House", mac="AA:BB:CC:DD:EE:FF", profile=day)
    entity = ZenProfileSelectEntity(_hub(), ctrl, [day, night])  # type: ignore[arg-type]
    with pytest.raises(HomeAssistantError):
        await entity.async_select_option("Night")
    assert entity.current_option == "Day"


@pytest.mark.parametrize(
    ("level", "scene", "expected"),
    [
        (0, None, SCENE_OFF),
        (200, None, SCENE_NONE),
        (None, None, SCENE_NONE),
        (180, 2, "Bright"),
    ],
)
def test_scene_select_reflects_group_off(level: int | None, scene: int | None, expected: str) -> None:
    entity = ZenGroupSceneSelectEntity(_hub(), _group(level=level, scene=scene))  # type: ignore[arg-type]
    assert entity.current_option == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("profiles", "refreshed"), [(["profile"], True), ([], False)])
async def test_state_refresh_rereads_active_profile(profiles: list[Any], refreshed: bool) -> None:
    """The profile can change while the listener is down, so reconnect re-reads it."""
    with patch.object(ZenHub, "__init__", lambda self, *a, **k: None):
        hub = ZenHub.__new__(ZenHub)
    hub.controller = MagicMock(refresh_state_from_controller=AsyncMock())
    hub.lights, hub.fans, hub.blinds, hub.groups, hub.motion_sensors = [], [], [], [], []
    hub.sv_switches, hub.sv_sensors = [], []
    hub.profiles = profiles
    hub._rate_limiter = RateLimiter(delay_between_batches=0)

    await hub._refresh_light_states()

    assert hub.controller.refresh_state_from_controller.await_count == (1 if refreshed else 0)


def test_event_before_entity_is_added_updates_state_without_writing() -> None:
    """Events are on before HA adds entities; writing then would raise (hass unset)."""
    inst = SimpleNamespace(address=SimpleNamespace(ctrl=CTRL, number=3), number=1, entity_id_string=lambda: "ecd3_1")
    sensor = SimpleNamespace(instance=inst, occupied=False, instance_label="Hall", label="Hall")
    entity = ZenMotionSensorEntity(_hub(), sensor)  # type: ignore[arg-type]

    sensor.occupied = True
    entity.update_occupied()

    # HA writes the already-updated state when it adds the entity.
    assert entity.is_on is True
