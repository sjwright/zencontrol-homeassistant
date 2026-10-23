"""Light platform for zencontrol-tpi (ZenLight and ZenGroup entities)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_RGBW_COLOR,
    ATTR_RGBWW_COLOR,
    ATTR_TRANSITION,
    ATTR_XY_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from zencontrol import (
    ZenColour,
    ZenControlGear,
    ZenGroup,
    ZenLight,
    ZenRgbColour,
    ZenTcColour,
    ZenXyColour,
)

from .const import DOMAIN, arc_to_brightness, brightness_to_arc
from .entity import ZenControllerEntity, as_zen_controller, ensure_command_accepted, raise_command_failed
from .hub import ZencontrolTpiConfigEntry, ZenHub
from .sub_devices import group_assignment_key, light_assignment_key

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ZencontrolTpiConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up light entities; entities are added after discovery completes."""
    hub = entry.runtime_data

    async def on_discovery() -> None:
        entities: list[LightEntity] = [ZenLightEntity(hub, light) for light in hub.lights]
        entities.extend(ZenGroupEntity(hub, group) for group in hub.groups if group.lights)
        if entities:
            async_add_entities(entities)

    hub.register_discovery_callback(on_discovery)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

# TPI/DALI CIE XY uses 0-0xFFFE; Home Assistant uses 0.0-1.0 floats.
_XY_MAX = 0xFFFE


def _build_supported_modes(features: dict[str, bool]) -> set[ColorMode]:
    modes: set[ColorMode] = set()
    if features.get("RGBWW"):
        modes.add(ColorMode.RGBWW)
    if features.get("RGBW"):
        modes.add(ColorMode.RGBW)
    if features.get("RGB"):
        modes.add(ColorMode.RGB)
    if features.get("temperature"):
        modes.add(ColorMode.COLOR_TEMP)
    if features.get("XY"):
        modes.add(ColorMode.XY)
    # BRIGHTNESS must not coexist with any richer mode - those already imply
    # brightness control. Only add it when the light supports dimming but
    # nothing else.
    if features.get("brightness") and not modes:
        modes.add(ColorMode.BRIGHTNESS)
    return modes or {ColorMode.ONOFF}


def _current_color_mode(supported: set[ColorMode], colour: ZenColour | None) -> ColorMode:
    """Determine the active color mode from the current colour object."""
    match colour:
        case ZenTcColour() if ColorMode.COLOR_TEMP in supported:
            return ColorMode.COLOR_TEMP
        case ZenRgbColour():
            for mode in (ColorMode.RGBWW, ColorMode.RGBW, ColorMode.RGB):
                if mode in supported:
                    return mode
        case ZenXyColour() if ColorMode.XY in supported:
            return ColorMode.XY
        case _:
            pass
    for mode in (
        ColorMode.RGBWW,
        ColorMode.RGBW,
        ColorMode.RGB,
        ColorMode.COLOR_TEMP,
        ColorMode.XY,
        ColorMode.BRIGHTNESS,
    ):
        if mode in supported:
            return mode
    return ColorMode.ONOFF


def _color_temp_kelvin(colour: ZenColour | None) -> int | None:
    match colour:
        case ZenTcColour(kelvin=kelvin):
            return kelvin
        case _:
            return None


def _rgb_color(colour: ZenColour | None) -> tuple[int, int, int] | None:
    match colour:
        case ZenRgbColour(r=r, g=g, b=b):
            return (r, g, b)
        case _:
            return None


def _rgbw_color(colour: ZenColour | None) -> tuple[int, int, int, int] | None:
    match colour:
        case ZenRgbColour(r=r, g=g, b=b, w=w):
            return (r, g, b, w or 0)
        case _:
            return None


def _rgbww_color(colour: ZenColour | None) -> tuple[int, int, int, int, int] | None:
    match colour:
        case ZenRgbColour(r=r, g=g, b=b, w=w, a=a):
            return (r, g, b, w or 0, a or 0)
        case _:
            return None


def _xy_color(colour: ZenColour | None) -> tuple[float, float] | None:
    match colour:
        case ZenXyColour(x=x, y=y):
            # Clamp to HA's 0.0-1.0 range (wire values can be 0xFFFF / no-change)
            return (
                min(1.0, max(0.0, x / _XY_MAX)),
                min(1.0, max(0.0, y / _XY_MAX)),
            )
        case _:
            return None


def _colour_from_turn_on_kwargs(kwargs: dict[str, Any]) -> ZenColour | None:
    """Build a ZenColour from HA turn_on colour kwargs, if any."""
    match (
        kwargs.get(ATTR_COLOR_TEMP_KELVIN),
        kwargs.get(ATTR_RGB_COLOR),
        kwargs.get(ATTR_RGBW_COLOR),
        kwargs.get(ATTR_RGBWW_COLOR),
        kwargs.get(ATTR_XY_COLOR),
    ):
        case (kelvin, None, None, None, None) if kelvin is not None:
            return ZenTcColour(kelvin=kelvin)
        case (None, (r, g, b), None, None, None):
            return ZenRgbColour(r=r, g=g, b=b, w=0, a=0, f=0)
        case (None, None, (r, g, b, w), None, None):
            return ZenRgbColour(r=r, g=g, b=b, w=w, a=0, f=0)
        case (None, None, None, (r, g, b, w, a), None):
            return ZenRgbColour(r=r, g=g, b=b, w=w, a=a, f=0)
        case (None, None, None, None, (x, y)):
            return ZenXyColour(
                x=max(0, min(_XY_MAX, round(x * _XY_MAX))),
                y=max(0, min(_XY_MAX, round(y * _XY_MAX))),
            )
        case _:
            return None


def _supported_features(modes: set[ColorMode]) -> LightEntityFeature:
    """Advertise TRANSITION only when the light/group can dim."""
    if modes - {ColorMode.ONOFF}:
        return LightEntityFeature.TRANSITION
    return LightEntityFeature(0)


def _transition_seconds(kwargs: dict[str, Any]) -> int | None:
    """Return an explicit HA transition in whole seconds, or None if unset.

    Home Assistant validates transition as a float (0-6553). TPI custom fade
    uses integer seconds, so values are rounded.
    """
    transition = kwargs.get(ATTR_TRANSITION)
    if transition is None:
        return None
    return round(float(transition))


async def _async_turn_off(target: ZenControlGear, *, transition: int | None) -> bool | None:
    """Turn off with default DALI fade, or an explicit custom fade duration."""
    if transition is not None:
        return await target.dali_custom_fade(0, transition)
    return await target.off(fade=True)


async def _async_set_level_or_colour(
    target: ZenControlGear,
    *,
    brightness: int | None,
    colour: ZenColour | None,
    transition: int | None = None,
) -> bool | None:
    """Apply brightness/colour to a ZenLight or ZenGroup, or just turn on.

    Colour-only commands use level 255 (0xFF) - TPI "no arc change" - matching
    the library default and Lumen's colour path. Re-sending the current arc (or
    254) would incorrectly force level 0 when the light is off.

    Without an explicit transition, use the fixture's configured DALI fade
    (fade=True). When HA supplies transition, brightness changes use
    dali_custom_fade() instead. Colour commands keep the default fade.

    Returns the library command result (None when the controller rejected it).
    """
    if brightness == 0:
        return await _async_turn_off(target, transition=transition)

    arc = brightness_to_arc(brightness) if brightness is not None else None
    if colour is not None:
        # The library silently drops a colour the target cannot render.
        if not target.supports_colour(colour):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unsupported_colour",
            )
        # 255 = mask / no change when paired with a colour command
        return await target.set(level=arc if arc is not None else 255, colour=colour, fade=True)
    if arc is not None:
        if transition is not None:
            return await target.dali_custom_fade(arc, transition)
        return await target.set(level=arc, fade=True)
    return await target.on(fade=True)


# ---------------------------------------------------------------------------
# ZenLightEntity
# ---------------------------------------------------------------------------


class ZenLightEntity(ZenControllerEntity, LightEntity):
    """HA entity wrapping a single DALI control gear (ZenLight)."""

    def __init__(self, hub: ZenHub, zen_light: ZenLight) -> None:
        ctrl = as_zen_controller(zen_light.address.ctrl)
        super().__init__(hub, ctrl, assignment_key=light_assignment_key(zen_light))
        self._light = zen_light

        self._attr_unique_id = f"{ctrl.name}_ecg_{zen_light.address.number}"
        self._suggested_object_id = zen_light.address.entity_id_string()
        self._attr_name = zen_light.sub_label or zen_light.label or f"Light {zen_light.address.number}"

        self._supported_modes = _build_supported_modes(zen_light.features)
        self._attr_supported_color_modes = self._supported_modes
        self._attr_supported_features = _supported_features(self._supported_modes)

        if min_k := zen_light.properties.get("min_kelvin"):
            self._attr_min_color_temp_kelvin = min_k
        if max_k := zen_light.properties.get("max_kelvin"):
            self._attr_max_color_temp_kelvin = max_k

        self._apply_state()
        hub.register_light_entity(zen_light, self)

    def _apply_state(self) -> None:
        """Copy current ZenLight state into HA _attr_* fields."""
        level = self._light.level
        colour = self._light.colour
        self._attr_is_on = None if level is None else level > 0
        self._attr_brightness = None if level is None else arc_to_brightness(level)
        self._attr_color_mode = _current_color_mode(self._supported_modes, colour)
        self._attr_color_temp_kelvin = _color_temp_kelvin(colour)
        self._attr_rgb_color = _rgb_color(colour)
        self._attr_rgbw_color = _rgbw_color(colour) if ColorMode.RGBW in self._supported_modes else None
        self._attr_rgbww_color = _rgbww_color(colour) if ColorMode.RGBWW in self._supported_modes else None
        self._attr_xy_color = _xy_color(colour) if ColorMode.XY in self._supported_modes else None

    def update_state(self) -> None:
        """Called by ZenHub when light level/colour changes."""
        self._apply_state()
        self.async_write_pushed_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            result = await _async_set_level_or_colour(
                self._light,
                brightness=kwargs.get(ATTR_BRIGHTNESS),
                colour=_colour_from_turn_on_kwargs(kwargs),
                transition=_transition_seconds(kwargs),
            )
            ensure_command_accepted("turn on light", result)
        except HomeAssistantError:
            raise
        except Exception as err:
            raise_command_failed("turn on light", err)

    async def async_turn_off(self, **kwargs: Any) -> None:
        try:
            result = await _async_turn_off(self._light, transition=_transition_seconds(kwargs))
            ensure_command_accepted("turn off light", result)
        except HomeAssistantError:
            raise
        except Exception as err:
            raise_command_failed("turn off light", err)


# ---------------------------------------------------------------------------
# ZenGroupEntity
# ---------------------------------------------------------------------------


class ZenGroupEntity(ZenControllerEntity, LightEntity):
    """HA entity wrapping a DALI group (ZenGroup)."""

    def __init__(self, hub: ZenHub, zen_group: ZenGroup) -> None:
        ctrl = as_zen_controller(zen_group.address.ctrl)
        super().__init__(hub, ctrl, assignment_key=group_assignment_key(zen_group))
        self._group = zen_group

        self._attr_unique_id = f"{ctrl.name}_group_{zen_group.address.number}"
        self._suggested_object_id = zen_group.address.entity_id_string()
        self._attr_name = zen_group.label or f"Group {zen_group.address.number}"

        # Derive color modes from member lights
        self._supported_modes = self._build_group_modes(zen_group)
        self._attr_supported_color_modes = self._supported_modes
        self._attr_supported_features = _supported_features(self._supported_modes)

        # Kelvin range from member lights
        self._set_kelvin_range(zen_group)

        self._apply_state()
        hub.register_group_entity(zen_group, self)

    @staticmethod
    def _build_group_modes(zen_group: ZenGroup) -> set[ColorMode]:
        modes: set[ColorMode] = set()
        for light in zen_group.lights:
            modes |= _build_supported_modes(light.features)
        # HA only allows ONOFF or BRIGHTNESS as the sole mode. A group mixing
        # relay-only and dimmable members can still dim, so ONOFF goes first;
        # BRIGHTNESS goes when any colour mode already implies dimming.
        if len(modes) > 1:
            modes.discard(ColorMode.ONOFF)
        if len(modes) > 1:
            modes.discard(ColorMode.BRIGHTNESS)
        return modes or {ColorMode.BRIGHTNESS}

    def _set_kelvin_range(self, zen_group: ZenGroup) -> None:
        min_k = max_k = None
        for light in zen_group.lights:
            lmin = light.properties.get("min_kelvin")
            lmax = light.properties.get("max_kelvin")
            if lmin is not None:
                min_k = lmin if min_k is None else min(min_k, lmin)
            if lmax is not None:
                max_k = lmax if max_k is None else max(max_k, lmax)
        if min_k:
            self._attr_min_color_temp_kelvin = min_k
        if max_k:
            self._attr_max_color_temp_kelvin = max_k

    def _apply_state(self) -> None:
        """Copy current ZenGroup state into HA _attr_* fields."""
        level = self._group.level
        colour = self._group.colour
        scene = self._group.scene
        # None when group is discoordinated (members at different levels).
        if level is None and colour is None and scene is None:
            self._attr_is_on = None
        else:
            self._attr_is_on = (level or 0) > 0
        self._attr_brightness = None if level is None else arc_to_brightness(level)
        self._attr_color_mode = _current_color_mode(self._supported_modes, colour)
        self._attr_color_temp_kelvin = _color_temp_kelvin(colour)
        self._attr_rgb_color = _rgb_color(colour)
        self._attr_rgbw_color = _rgbw_color(colour) if ColorMode.RGBW in self._supported_modes else None
        self._attr_rgbww_color = _rgbww_color(colour) if ColorMode.RGBWW in self._supported_modes else None
        self._attr_xy_color = _xy_color(colour) if ColorMode.XY in self._supported_modes else None

    def update_state(self) -> None:
        """Called by ZenHub when group level/colour/scene changes."""
        self._apply_state()
        self.async_write_pushed_state()

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            result = await _async_set_level_or_colour(
                self._group,
                brightness=kwargs.get(ATTR_BRIGHTNESS),
                colour=_colour_from_turn_on_kwargs(kwargs),
                transition=_transition_seconds(kwargs),
            )
            ensure_command_accepted("turn on group", result)
        except HomeAssistantError:
            raise
        except Exception as err:
            raise_command_failed("turn on group", err)

    async def async_turn_off(self, **kwargs: Any) -> None:
        try:
            result = await _async_turn_off(self._group, transition=_transition_seconds(kwargs))
            ensure_command_accepted("turn off group", result)
        except HomeAssistantError:
            raise
        except Exception as err:
            raise_command_failed("turn off group", err)
