"""Shared controller ready-wait and bus discovery."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from zencontrol import (
    ZenAbsoluteInput,
    ZenBlind,
    ZenButton,
    ZenControl,
    ZenController,
    ZenFan,
    ZenGroup,
    ZenLight,
    ZenMotionSensor,
    ZenProfile,
    ZenSystemVariable,
)
from zencontrol.exceptions import ZenConnectionError, ZenTimeoutError

from .const import (
    CONTROLLER_READY_POLL_INTERVAL,
    CONTROLLER_READY_QUERY_TIMEOUT,
    CONTROLLER_READY_WAIT_MAX,
)

_LOGGER = logging.getLogger(__name__)


class ControllerNotReadyError(Exception):
    """Controller did not become ready within the wait budget."""


# Transport / readiness failures → ConfigEntryNotReady (HA will retry).
# Everything else should surface after cleanup so programming defects are visible.
RETRYABLE_SETUP_ERRORS: tuple[type[BaseException], ...] = (
    ControllerNotReadyError,
    TimeoutError,
    OSError,
    ZenConnectionError,
    ZenTimeoutError,
)


def sysvar_platforms(label: str | None) -> tuple[bool, bool]:
    """Return (as_sensor, as_switch) for a system variable label.

    The README contract is a label *suffix*: "… sensor" (incl. "… lux sensor")
    or "… switch". A substring match would also pick up e.g. "Switchboard temp".
    Unmatched SVs are not exposed.
    """
    folded = (label or "").strip().casefold()
    return folded.endswith("sensor"), folded.endswith("switch")


@dataclass(slots=True)
class DiscoveredEntities:
    """Sorted, classified entities from a bus scan."""

    lights: list[ZenLight] = field(default_factory=list)
    fans: list[ZenFan] = field(default_factory=list)
    blinds: list[ZenBlind] = field(default_factory=list)
    groups: list[ZenGroup] = field(default_factory=list)
    buttons: list[ZenButton] = field(default_factory=list)
    motion_sensors: list[ZenMotionSensor] = field(default_factory=list)
    absolute_inputs: list[ZenAbsoluteInput] = field(default_factory=list)
    sv_switches: list[ZenSystemVariable] = field(default_factory=list)
    sv_sensors: list[ZenSystemVariable] = field(default_factory=list)
    profiles: list[ZenProfile] = field(default_factory=list)


async def wait_until_controller_ready(
    zen: ZenControl,
    ctrl: ZenController,
    *,
    max_wait: float = CONTROLLER_READY_WAIT_MAX,
    on_unreachable: Callable[[], None] | None = None,
    on_starting: Callable[[], None] | None = None,
) -> None:
    """Poll until ready, then interview. Raises ControllerNotReadyError.

    max_wait=0 checks once, so a booting controller fails at once instead of
    being polled (entry setup relies on this; see ZenHub._check_controller_ready).
    """
    deadline = asyncio.get_running_loop().time() + max_wait
    while True:
        try:
            ready = await asyncio.wait_for(
                zen.commands.query_controller_startup_complete(ctrl),
                timeout=CONTROLLER_READY_QUERY_TIMEOUT,
            )
        except (TimeoutError, ZenTimeoutError):
            # Commands raise ZenTimeoutError (not TimeoutError) when the
            # controller does not answer, so treat both as unreachable.
            ready = None

        if ready is True:
            break
        if ready is None:
            if on_unreachable is not None:
                on_unreachable()
            raise ControllerNotReadyError(
                f"Cannot reach controller {ctrl.label} ({ctrl.host})"
            )
        if on_starting is not None:
            on_starting()
        if asyncio.get_running_loop().time() >= deadline:
            raise ControllerNotReadyError(f"Controller {ctrl.label} ({ctrl.host}) is still starting up")
        _LOGGER.info(
            "Controller %s still starting up, retrying in %ds…",
            ctrl.label,
            CONTROLLER_READY_POLL_INTERVAL,
        )
        await asyncio.sleep(CONTROLLER_READY_POLL_INTERVAL)

    await ctrl.interview()


async def discover_controller_entities(
    zen: ZenControl,
    controller: ZenController | None = None,
) -> DiscoveredEntities:
    """Scan the bus; scope to controller when given."""
    gear, instances, groups, profiles, sysvars = await asyncio.gather(
        zen.get_control_gear(ctrl=controller),
        zen.get_instances(ctrl=controller),
        zen.get_groups(ctrl=controller),
        zen.get_profiles(ctrl=controller),
        zen.get_system_variables(ctrl=controller),
    )
    lights = [g for g in gear if isinstance(g, ZenLight)]
    fans = [g for g in gear if isinstance(g, ZenFan)]
    blinds = [g for g in gear if isinstance(g, ZenBlind)]

    buttons = [e for e in instances if isinstance(e, ZenButton)]
    motion_sensors = [e for e in instances if isinstance(e, ZenMotionSensor)]
    absolute_inputs = [e for e in instances if isinstance(e, ZenAbsoluteInput)]
    found = DiscoveredEntities(
        lights=sorted(lights, key=lambda lt: lt.address.number),
        fans=sorted(fans, key=lambda f: f.address.number),
        blinds=sorted(blinds, key=lambda b: b.address.number),
        groups=sorted(groups, key=lambda g: g.address.number),
        buttons=sorted(buttons, key=lambda b: (b.instance.address.number, b.instance.number)),
        motion_sensors=sorted(motion_sensors, key=lambda s: (s.instance.address.number, s.instance.number)),
        absolute_inputs=sorted(absolute_inputs, key=lambda a: (a.instance.address.number, a.instance.number)),
        profiles=sorted(profiles, key=lambda p: (p.ctrl.name, p.number)),
    )
    for sv in sorted(sysvars, key=lambda s: s.id):
        as_sensor, as_switch = sysvar_platforms(sv.label)
        if as_switch:
            found.sv_switches.append(sv)
        if as_sensor:
            found.sv_sensors.append(sv)
    return found
