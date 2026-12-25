"""Domain-owned ZenControl client shared by all config entries."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any, cast

import zencontrol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from zencontrol import (
    DiscoveredController,
    ZenAbsoluteInput,
    ZenBlind,
    ZenButton,
    ZenController,
    ZenFan,
    ZenGroup,
    ZenLight,
    ZenMotionSensor,
    ZenProfile,
    ZenSystemVariable,
)

from .const import (
    CONF_LABEL,
    CONF_MAC,
    CONF_NAME,
    CONTROLLER_STATUS_UNREACHABLE,
    DEFAULT_PORT,
    DOMAIN,
    ControllerConfig,
    controller_from_entry_data,
    controller_tcp,
    controller_unicast,
    entry_data_for_controller,
    normalize_mac,
    normalize_mac_id,
)
from .entity import as_zen_controller
from .entry_helpers import config_entry_for_host, config_entry_for_mac, mac_is_configured
from .network import async_lookup_mac, is_discoverable_ip, is_ip_address, is_local_ip

if TYPE_CHECKING:
    from .hub import ZenHub

_LOGGER = logging.getLogger(__name__)

DATA_RUNTIME = "runtime"

# Keepalive reports an unreachable controller every 30 s; check a candidate new
# address (ARP lookup, warning) at most this often.
MOVE_RECHECK_SECONDS = 600.0
MAX_MOVE_CHECKS = 64
MAX_PENDING_DISCOVERY_OFFERS = 16


def mac_mismatch_issue_id(entry_id: str) -> str:
    """Repair issue raised when a configured host reports a different MAC."""
    return f"mac_mismatch_{entry_id}"


class RuntimeClosedError(HomeAssistantError):
    """The shared runtime was closed while an entry waited to attach."""


def async_get_runtime(hass: HomeAssistant) -> SharedZenRuntime | None:
    """Return the shared runtime if it exists."""
    return hass.data.get(DOMAIN, {}).get(DATA_RUNTIME)


class SharedZenRuntime:
    """One ZenControl / event listener for every loaded config entry.

    Entries attach and detach by MAC. The client is started when the first
    attached hub finishes setup, and closed when the last entry detaches.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.zen = zencontrol.ZenControl(logger=_LOGGER)
        self._hubs_by_entry: dict[str, ZenHub] = {}
        self._hubs_by_mac: dict[str, ZenHub] = {}
        self._controllers_by_entry: dict[str, ZenController] = {}
        self._next_controller_id = 1
        self._started = False
        self._started_with_ctrl: ZenController | None = None
        self._listener_up = False
        self._stopping = False
        self._start_lock = asyncio.Lock()
        self._attach_lock = asyncio.Lock()
        # (entry_id, new host) -> monotonic time of the last move check.
        self._move_checks: dict[tuple[str, str], float] = {}
        # MAC IDs and tasks for in-flight discovery enrichment / config-flow offers.
        self._pending_discovery_macs: set[str] = set()
        self._discovery_tasks: set[asyncio.Task[Any]] = set()

        self.zen.callbacks.on_connect = self._on_connect
        self.zen.callbacks.on_disconnect = self._on_disconnect
        self.zen.callbacks.on_resync = self._on_resync
        self.zen.callbacks.light_change = self._on_light_change
        self.zen.callbacks.fan_change = self._on_fan_change
        self.zen.callbacks.blind_change = self._on_blind_change
        self.zen.callbacks.group_change = self._on_group_change
        self.zen.callbacks.button_press = self._on_button_press
        self.zen.callbacks.button_long_press = self._on_button_long_press
        self.zen.callbacks.motion_event = self._on_motion_event
        self.zen.callbacks.absolute_input_change = self._on_absolute_input_change
        self.zen.callbacks.system_variable_change = self._on_sv_change
        self.zen.callbacks.profile_change = self._on_profile_change
        self.zen.callbacks.controller_discovered = self._on_controller_discovered
        self.zen.callbacks.controller_status_change = self._on_controller_status

    @property
    def listener_up(self) -> bool:
        """Return True when the shared event listener is connected."""
        return self._listener_up

    @property
    def started(self) -> bool:
        """Return True when the shared ZenControl client has been started."""
        return self._started

    @classmethod
    def async_get_or_create(cls, hass: HomeAssistant) -> SharedZenRuntime:
        """Return the domain runtime, creating it if needed."""
        domain_data = hass.data.setdefault(DOMAIN, {})
        runtime = domain_data.get(DATA_RUNTIME)
        if runtime is None:
            runtime = cls(hass)
            domain_data[DATA_RUNTIME] = runtime
            _LOGGER.debug("Created shared zencontrol runtime")
        return runtime

    def hub_for_controller(self, zen_ctrl: ZenController) -> ZenHub | None:
        """Return the hub that owns this controller, if attached."""
        if zen_ctrl.mac:
            return self._hubs_by_mac.get(normalize_mac_id(str(zen_ctrl.mac)))
        for hub in self._hubs_by_entry.values():
            if hub.controller is not None and hub.controller.name == zen_ctrl.name:
                return hub
        return None

    async def async_attach(
        self,
        hub: ZenHub,
        ctrl_cfg: ControllerConfig,
    ) -> ZenController:
        """Register a controller for this hub and return the ZenController."""
        async with self._attach_lock:
            # The last entry's detach closes the runtime under this lock; an
            # attach queued behind it must not bind to the closed client.
            if self._stopping:
                raise RuntimeClosedError("Shared zencontrol runtime is closed")
            entry_id = hub.entry.entry_id
            if entry_id in self._hubs_by_entry:
                raise HomeAssistantError(f"Config entry {entry_id} is already attached to the runtime")

            mac = normalize_mac(str(ctrl_cfg[CONF_MAC]))
            mac_id = normalize_mac_id(mac)
            if mac_id in self._hubs_by_mac:
                raise HomeAssistantError(f"Controller {mac} is already attached by another entry")

            controller_id = self._next_controller_id
            self._next_controller_id += 1
            ctrl = self.zen.add_controller(
                id=controller_id,
                name=ctrl_cfg[CONF_NAME],
                label=ctrl_cfg[CONF_LABEL],
                host=ctrl_cfg["host"],
                port=int(ctrl_cfg.get("port", DEFAULT_PORT)),
                mac=mac,
                tcp=controller_tcp(ctrl_cfg),
                unicast=controller_unicast(ctrl_cfg),
            )

            self._hubs_by_entry[entry_id] = hub
            self._hubs_by_mac[mac_id] = hub
            self._controllers_by_entry[entry_id] = ctrl

            # Do not configure TPI events here - the controller may still be
            # booting. ZenHub enables events only after query_controller_startup_complete.

            _LOGGER.info(
                "Attached controller %s (%s) to shared runtime (%d entries)",
                ctrl.label,
                mac,
                len(self._hubs_by_entry),
            )
            return ctrl

    async def async_configure_controller_events(self, ctrl: ZenController | None) -> None:
        """Enable TPI events for a controller that is already ready.

        No-op when the shared listener is not running yet, or when
        async_ensure_started already attached this exact controller.
        """
        if not self._started or ctrl is None:
            return
        if ctrl is self._started_with_ctrl:
            self._started_with_ctrl = None
            return
        try:
            configured = await self.zen.configure_controller_events(ctrl)
        except Exception as err:
            raise HomeAssistantError(f"Failed to enable TPI events for {ctrl.label}") from err
        if not configured:
            # The keepalive only re-asserts existing bindings, so an unbound
            # controller would stay deaf to events; retry the entry instead.
            raise ConfigEntryNotReady(f"Failed to enable TPI events for {ctrl.label}")

    async def async_detach(self, entry_id: str) -> None:
        """Unregister a hub; close the client when no entries remain."""
        async with self._attach_lock:
            hub = self._hubs_by_entry.pop(entry_id, None)
            ctrl = self._controllers_by_entry.pop(entry_id, None)
            if hub is None and ctrl is None:
                return

            if ctrl is not None and ctrl.mac:
                self._hubs_by_mac.pop(normalize_mac_id(str(ctrl.mac)), None)
            elif hub is not None and hub.controller is not None and hub.controller.mac:
                self._hubs_by_mac.pop(normalize_mac_id(str(hub.controller.mac)), None)

            if ctrl is None and hub is not None:
                ctrl = hub.controller

            if ctrl is not None:
                try:
                    await self.zen.remove_controller(ctrl)
                except Exception:
                    _LOGGER.exception("Error removing controller for entry %s", entry_id)

            if hub is not None:
                hub.controller = None

            if self._hubs_by_entry or self._controllers_by_entry:
                _LOGGER.info(
                    "Detached entry %s from shared runtime (%d remain)",
                    entry_id,
                    len(self._hubs_by_entry),
                )
                return

            _LOGGER.info("Last entry detached; closing shared zencontrol runtime")
            await self.async_close()

    async def async_ensure_started(self, ctrl: ZenController | None = None) -> None:
        """Start the shared event listener if it is not already running.

        When ``ctrl`` is given, only that ready controller is attached on start
        so an offline or booting sibling entry cannot block it.
        """
        async with self._start_lock:
            if self._started or self._stopping:
                return
            if ctrl is not None:
                await self.zen.start(controllers=[ctrl])
                self._started_with_ctrl = ctrl
            else:
                await self.zen.start()
            self._started = True
            self._listener_up = True

    async def async_close(self) -> None:
        """Stop the client and remove this runtime from hass.data."""
        if self._stopping:
            return
        self._stopping = True
        self._listener_up = False
        self._started = False
        self._started_with_ctrl = None
        self._hubs_by_entry.clear()
        self._hubs_by_mac.clear()
        self._controllers_by_entry.clear()
        self._move_checks.clear()

        discovery_tasks = list(self._discovery_tasks)
        self._discovery_tasks.clear()
        for task in discovery_tasks:
            task.cancel()
        if discovery_tasks:
            await asyncio.gather(*discovery_tasks, return_exceptions=True)
        self._pending_discovery_macs.clear()

        zen = self.zen
        await zen.aclose()
        zen.callbacks.on_connect = None
        zen.callbacks.on_disconnect = None
        zen.callbacks.on_resync = None
        zen.callbacks.light_change = None
        zen.callbacks.fan_change = None
        zen.callbacks.blind_change = None
        zen.callbacks.group_change = None
        zen.callbacks.button_press = None
        zen.callbacks.button_long_press = None
        zen.callbacks.motion_event = None
        zen.callbacks.absolute_input_change = None
        zen.callbacks.system_variable_change = None
        zen.callbacks.profile_change = None
        zen.callbacks.controller_discovered = None
        zen.callbacks.controller_status_change = None

        domain_data = self.hass.data.get(DOMAIN)
        if isinstance(domain_data, dict) and domain_data.get(DATA_RUNTIME) is self:
            domain_data.pop(DATA_RUNTIME, None)
            if not domain_data:
                self.hass.data.pop(DOMAIN, None)

    # ------------------------------------------------------------------
    # Callbacks → per-entry hubs
    # ------------------------------------------------------------------

    async def _on_connect(self) -> None:
        _LOGGER.info("zencontrol event listener connected")
        self._listener_up = True

        async def _notify(hub: ZenHub) -> None:
            # One failing controller must not stop the others being probed.
            try:
                await hub.handle_listener_connect()
            except Exception:
                _LOGGER.exception("Listener-connect handling failed for entry %s", hub.entry.entry_id)

        await asyncio.gather(*(_notify(hub) for hub in list(self._hubs_by_entry.values())))

    async def _on_disconnect(self) -> None:
        _LOGGER.info("zencontrol event listener disconnected")
        self._listener_up = False
        for hub in list(self._hubs_by_entry.values()):
            hub.handle_listener_disconnect()

    async def _on_resync(self) -> None:
        """Event session restored after a gap - re-poll without flipping availability."""
        _LOGGER.info("zencontrol event listener resynced after session gap")

        async def _resync(hub: ZenHub) -> None:
            try:
                await hub.handle_listener_resync()
            except Exception:
                _LOGGER.exception("Resync handling failed for entry %s", hub.entry.entry_id)

        await asyncio.gather(*(_resync(hub) for hub in list(self._hubs_by_entry.values())))

    async def _on_controller_status(self, ctrl: Any, status: str) -> None:
        # zencontrol-python 1.0.0 typed this Protocol against api.ZenController;
        # runtime always passes the interface subclass.
        zen_ctrl = as_zen_controller(ctrl)
        hub = self.hub_for_controller(zen_ctrl)
        if hub is not None:
            await hub.handle_controller_status(status)
            if status == CONTROLLER_STATUS_UNREACHABLE and zen_ctrl.mac:
                # Events route by MAC, so a controller on a new DHCP lease keeps
                # delivering them while commands to the old host time out.
                source = self.zen.event_source_for(zen_ctrl)
                if source:
                    self._schedule_follow_move(hub.entry, normalize_mac(str(zen_ctrl.mac)), source)

    async def _on_light_change(self, *, light: ZenLight) -> None:
        hub = self.hub_for_controller(as_zen_controller(light.address.ctrl))
        if hub is not None:
            hub.handle_light_change(light)

    async def _on_fan_change(self, *, fan: ZenFan) -> None:
        hub = self.hub_for_controller(as_zen_controller(fan.address.ctrl))
        if hub is not None:
            hub.handle_fan_change(fan)

    async def _on_blind_change(self, *, blind: ZenBlind) -> None:
        hub = self.hub_for_controller(as_zen_controller(blind.address.ctrl))
        if hub is not None:
            hub.handle_blind_change(blind)

    async def _on_group_change(
        self,
        *,
        group: ZenGroup,
        discoordinated: bool = False,
    ) -> None:
        hub = self.hub_for_controller(as_zen_controller(group.address.ctrl))
        if hub is not None:
            hub.handle_group_change(group)

    async def _on_button_press(self, button: ZenButton) -> None:
        hub = self.hub_for_controller(as_zen_controller(button.instance.address.ctrl))
        if hub is not None:
            hub.handle_button_press(button)

    async def _on_button_long_press(self, button: ZenButton) -> None:
        hub = self.hub_for_controller(as_zen_controller(button.instance.address.ctrl))
        if hub is not None:
            hub.handle_button_long_press(button)

    async def _on_motion_event(self, *, sensor: ZenMotionSensor) -> None:
        hub = self.hub_for_controller(as_zen_controller(sensor.instance.address.ctrl))
        if hub is not None:
            hub.handle_motion_event(sensor)

    async def _on_absolute_input_change(self, *, absolute_input: ZenAbsoluteInput) -> None:
        hub = self.hub_for_controller(as_zen_controller(absolute_input.instance.address.ctrl))
        if hub is not None:
            hub.handle_absolute_input_change(absolute_input)

    async def _on_sv_change(
        self,
        *,
        system_variable: ZenSystemVariable,
        by_me: bool = False,
    ) -> None:
        if system_variable.value is None:
            return
        hub = self.hub_for_controller(system_variable.ctrl)
        if hub is not None:
            hub.handle_sv_change(system_variable, by_me=by_me)

    async def _on_profile_change(self, profile: ZenProfile) -> None:
        hub = self.hub_for_controller(profile.ctrl)
        if hub is not None:
            hub.handle_profile_change(profile)

    def _open_discovery_flows(self) -> list[Any]:
        """Return unfinished HA discovery flows for this integration."""
        flows = self.hass.config_entries.flow.async_progress_by_handler(
            DOMAIN,
            include_uninitialized=True,
            match_context={"source": "discovery"},
        )
        return flows if isinstance(flows, list) else []

    @staticmethod
    def _open_discovery_mac_ids(flows: list[Any]) -> set[str]:
        mac_ids: set[str] = set()
        for flow in flows:
            if not isinstance(flow, dict):
                continue
            context = flow.get("context")
            if isinstance(context, dict):
                unique_id = context.get("unique_id")
                if isinstance(unique_id, str) and unique_id:
                    mac_ids.add(unique_id)
        return mac_ids

    def _defer_discovered_mac(self, mac: str) -> None:
        """Keep the sighting in DiscoveryLog (for manual scans) while allowing re-offer."""
        identities = getattr(self.zen, "identities", None)
        defer = getattr(identities, "defer", None)
        if callable(defer):
            defer(mac=mac)

    async def _on_controller_discovered(self, discovered: DiscoveredController) -> None:
        """Schedule enrichment + discovery flow off the event consumer path."""
        if self._stopping:
            return
        mac = discovered.mac
        host = discovered.host
        if not mac or not host:
            return
        mac_n = normalize_mac(str(mac))
        mac_id = normalize_mac_id(mac_n)

        if (entry := config_entry_for_mac(self.hass, mac_id)) is not None:
            # Attached controllers route by MAC and never land here, so this one
            # is detached (e.g. retrying setup) and may be at a new address.
            self._schedule_follow_move(entry, mac_n, str(host))
            return
        if mac_id in self._hubs_by_mac:
            return
        if (entry := config_entry_for_host(self.hass, str(host))) is not None:
            # A configured host speaking with an unknown MAC is almost always a
            # mistyped MAC (its events are being dropped), not a new controller.
            self._report_mac_mismatch(entry, observed_mac=mac_n, host=str(host))
            return
        if not is_discoverable_ip(str(host)):
            _LOGGER.debug("Ignoring discovered controller %s from non-discoverable IP %s", mac_n, host)
            self._defer_discovered_mac(mac_n)
            return

        open_flows = self._open_discovery_flows()
        if mac_id in self._pending_discovery_macs or mac_id in self._open_discovery_mac_ids(open_flows):
            return
        if len(open_flows) + len(self._pending_discovery_macs) >= MAX_PENDING_DISCOVERY_OFFERS:
            # Defer so manual discover() still sees this controller and a future
            # packet re-offers it once an open discovery slot frees.
            self._defer_discovered_mac(mac_n)
            return

        # Identity-only callback must not await command queries on the consumer.
        self._pending_discovery_macs.add(mac_id)
        task = self.hass.async_create_task(self._async_offer_discovered(discovered, mac_id))
        if isinstance(task, asyncio.Task):
            self._discovery_tasks.add(task)
            task.add_done_callback(self._discovery_tasks.discard)

    def _schedule_follow_move(self, entry: ConfigEntry, mac: str, new_host: str) -> None:
        """Check whether a configured controller has moved to new_host."""
        ctrl_cfg = controller_from_entry_data(entry.data)
        if ctrl_cfg is None or entry.disabled_by is not None:
            return
        old_host = str(ctrl_cfg.get(CONF_HOST, "")).strip()
        # A hostname follows DNS; only an IP address entered by hand goes stale.
        if new_host == old_host or not is_ip_address(old_host) or not is_local_ip(new_host):
            return
        key = (entry.entry_id, new_host)
        now = time.monotonic()
        expired = [k for k, ts in self._move_checks.items() if now - ts >= MOVE_RECHECK_SECONDS]
        for expired_key in expired:
            del self._move_checks[expired_key]
        if key in self._move_checks:
            return
        if len(self._move_checks) >= MAX_MOVE_CHECKS:
            return
        self._move_checks[key] = now
        self.hass.async_create_task(self._async_follow_move(entry, mac, old_host, new_host))

    async def _async_follow_move(self, entry: ConfigEntry, mac: str, old_host: str, new_host: str) -> None:
        """Point the entry at new_host once ARP confirms the controller's MAC there.

        Event packets carry a MAC anyone on the LAN can forge, so they only
        nominate the new address; ARP must agree before commands are redirected.
        ARP confirmation is best-effort only, not cryptographic authentication,
        as ARP itself is unauthenticated on the LAN.
        """
        arp_mac = await async_lookup_mac(self.hass, new_host)
        if arp_mac is None or normalize_mac_id(arp_mac) != normalize_mac_id(mac):
            _LOGGER.warning(
                "Controller %s (%s) is sending events from %s instead of %s, but ARP could not "
                "confirm its MAC there (found %s). Use Reconfigure if it has moved",
                entry.title,
                mac,
                new_host,
                old_host,
                arp_mac,
            )
            return
        ctrl_cfg = controller_from_entry_data(entry.data)
        if ctrl_cfg is None or str(ctrl_cfg.get(CONF_HOST, "")).strip() != old_host:
            return  # Reconfigured meanwhile.
        _LOGGER.warning("Controller %s (%s) moved from %s to %s; updating its address", entry.title, mac, old_host, new_host)
        updated = cast(ControllerConfig, {**ctrl_cfg, CONF_HOST: new_host})
        self.hass.config_entries.async_update_entry(entry, data=entry_data_for_controller(updated))
        self.hass.config_entries.async_schedule_reload(entry.entry_id)

    def _report_mac_mismatch(self, entry: ConfigEntry, *, observed_mac: str, host: str) -> None:
        """Raise a repair: events from this entry's host carry a different MAC."""
        ctrl_cfg = controller_from_entry_data(entry.data)
        if ctrl_cfg is None:
            return
        configured_mac = normalize_mac(str(ctrl_cfg.get(CONF_MAC, "")))
        _LOGGER.warning(
            "Controller %s at %s sends events as MAC %s, but is configured as %s; its events are being ignored",
            entry.title,
            host,
            observed_mac,
            configured_mac,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            mac_mismatch_issue_id(entry.entry_id),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="mac_mismatch",
            translation_placeholders={
                "controller": entry.title,
                "host": host,
                "configured_mac": configured_mac,
                "observed_mac": observed_mac,
            },
        )

    async def _async_offer_discovered(
        self,
        discovered: DiscoveredController,
        mac_id: str | None = None,
    ) -> None:
        """Probe controller label, then start a discovery config flow."""
        pending_key = mac_id or normalize_mac_id(normalize_mac(str(discovered.mac)))
        try:
            try:
                enriched = await self.zen.enrich_discovered(discovered)
            except Exception:
                _LOGGER.debug(
                    "Label probe failed for discovered controller %s (%s)",
                    discovered.host,
                    discovered.mac,
                    exc_info=True,
                )
                enriched = discovered

            if self._stopping:
                return

            mac_n = normalize_mac(str(enriched.mac))
            mac_key = normalize_mac_id(mac_n)
            if mac_is_configured(self.hass, mac_key) or mac_key in self._hubs_by_mac:
                return

            open_flows = self._open_discovery_flows()
            if mac_key in self._open_discovery_mac_ids(open_flows):
                return
            if len(open_flows) >= MAX_PENDING_DISCOVERY_OFFERS:
                self._defer_discovered_mac(mac_n)
                return

            label = (enriched.label or "").strip() or mac_n
            port = int(enriched.port or DEFAULT_PORT)
            host = enriched.host
            if not is_discoverable_ip(str(host)):
                _LOGGER.debug("Ignoring enriched controller %s from non-discoverable IP %s", mac_n, host)
                self._defer_discovered_mac(mac_n)
                return
            _LOGGER.info(
                "Discovered zencontrol controller %s (%s) label=%r",
                host,
                mac_n,
                label,
            )
            await self.hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "discovery"},
                data={
                    "host": host,
                    "port": port,
                    "mac": mac_n,
                    "label": label,
                },
            )
        finally:
            self._pending_discovery_macs.discard(pending_key)

