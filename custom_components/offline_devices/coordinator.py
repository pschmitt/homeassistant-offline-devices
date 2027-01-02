"""Coordinator for the Offline Devices integration."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_IGNORED_INTEGRATIONS,
    CONF_IGNORED_LABELS,
    CONF_IGNORED_NAMES,
    CONF_MIN_OFFLINE_AGE,
    CONF_MIN_OFFLINE_AGE_MATTER,
    CONF_MIN_OFFLINE_AGE_ZHA,
    CONF_MIN_OFFLINE_AGE_ZWAVE,
    CONF_SCAN_INTERVAL,
    DEFAULT_IGNORED_INTEGRATIONS,
    DEFAULT_IGNORED_LABELS,
    DEFAULT_IGNORED_NAMES,
    DEFAULT_MIN_OFFLINE_AGE,
    DEFAULT_MIN_OFFLINE_AGE_MATTER,
    DEFAULT_MIN_OFFLINE_AGE_ZHA,
    DEFAULT_MIN_OFFLINE_AGE_ZWAVE,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    DOMAIN_MATTER,
    DOMAIN_ZHA,
    DOMAIN_ZWAVE,
    MIN_REMEMBERED_OUTAGE,
    SAVE_DELAY,
    STATE_UNAVAILABLE,
    STORAGE_VERSION,
)
from .models import OfflineDevice, OfflineReport

_LOGGER = logging.getLogger(__name__)

# Matches labels like "offline_24h" or "offline_2d" (case-insensitive).
_LABEL_OFFLINE_AGE_RE = re.compile(r"^offline_(\d+)([hd])$", re.IGNORECASE)


def _label_min_offline_age(labels: set[str]) -> int | None:
    """Return a per-device min offline age in seconds from a label, or None.

    Recognises labels of the form ``offline_<N>h`` (hours) and
    ``offline_<N>d`` (days).  The first matching label wins.
    """
    for label in labels:
        m = _LABEL_OFFLINE_AGE_RE.match(label)
        if m:
            value = int(m.group(1))
            unit = m.group(2).lower()
            return value * (3600 if unit == "h" else 86400)
    return None


def _is_ignored(name: str, ignored_names: list[str]) -> bool:
    """Return True when a device name matches a configured ignore substring."""
    lowered = name.casefold()
    return any(token and token.casefold() in lowered for token in ignored_names)


def _has_privacy_mode_on(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    device_id: str,
) -> bool:
    """Return True when a non-disabled 'privacy mode' switch on the device is on.

    Some integrations (e.g. Reolink) put all operational entities unavailable
    when privacy mode is active while the privacy-mode switch itself stays
    reachable.  Because that switch carries entity_category=config it is
    excluded from the meaningful-entity set, which would otherwise cause the
    device to be falsely reported as offline.
    """
    for entry in entity_registry.entities.values():
        if entry.device_id != device_id:
            continue
        if entry.disabled_by is not None:
            continue
        if not entry.entity_id.startswith("switch."):
            continue
        name = (entry.name or entry.original_name or "").casefold()
        if "privacy" not in name:
            continue
        state = hass.states.get(entry.entity_id)
        if state is not None and state.state == "on":
            return True
    return False


def _smart_bulb_relay_off_devices(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
) -> set[str]:
    """Return device IDs of smart bulbs whose smart_bulb_relay relay is off.

    When a relay powering a smart bulb is switched off, the bulb is
    intentionally unpowered and will inevitably go unavailable.  Suppressing it
    here avoids duplicating the relay-off alert.
    """
    result: set[str] = set()
    for entry in entity_registry.entities.values():
        if entry.platform != "smart_bulb_relay" or entry.domain != "switch":
            continue
        if entry.disabled_by is not None:
            continue
        sw_state = hass.states.get(entry.entity_id)
        if sw_state is None:
            continue
        relay_eid = sw_state.attributes.get("relay_entity_id")
        light_eid = sw_state.attributes.get("light_entity_id")
        if not relay_eid or not light_eid:
            continue
        relay_state = hass.states.get(relay_eid)
        if relay_state is None or relay_state.state != "off":
            continue
        light_entry = entity_registry.async_get(light_eid)
        if light_entry is not None and light_entry.device_id:
            result.add(light_entry.device_id)
    return result


def _meaningful_entities_by_device(
    entity_registry: er.EntityRegistry,
) -> dict[str, list[str]]:
    """Map device_id -> entity_ids that signal reachability.

    Mirrors the previous shell implementation: enabled entities only, no
    diagnostic/config entities (e.g. ZHA/HomeKit "identify" buttons that stay
    ``unknown`` rather than ``unavailable`` when a device drops off), and no
    stateless ``event.*`` entities.
    """
    result: dict[str, list[str]] = {}
    for entry in entity_registry.entities.values():
        if entry.device_id is None:
            continue
        if entry.disabled_by is not None:
            continue
        if entry.entity_category is not None:
            continue
        if entry.entity_id.startswith("event."):
            continue
        result.setdefault(entry.device_id, []).append(entry.entity_id)
    return result


def offline_since_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, str]]:
    """Return the store that keeps outage start times across restarts."""
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")


class OfflineDevicesCoordinator(DataUpdateCoordinator[OfflineReport]):
    """Evaluate which Home Assistant devices are fully unavailable."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            logger=_LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=timedelta(
                seconds=config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
            ),
        )
        # Cached by _compute(); read by DeviceOfflineBinarySensor.is_on so that
        # each per-device sensor does not re-walk the full entity registry.
        self.entities_by_device: dict[str, list[str]] = {}
        # When each ongoing outage began. An entity's last_changed is reset by
        # every restart, so it cannot tell on its own.
        self._offline_since: dict[str, datetime] = {}
        self._store = offline_since_store(hass, config_entry)

    async def async_load_offline_since(self) -> None:
        """Load the outage start times saved before the last restart."""
        stored = await self._store.async_load() or {}
        self._offline_since = {
            device_id: since
            for device_id, value in stored.items()
            if (since := dt_util.parse_datetime(value)) is not None
        }

    async def async_save_offline_since(self) -> None:
        """Write the outage start times now, replacing any pending write."""
        await self._store.async_save(self._offline_since_data())

    @callback
    def _offline_since_data(self) -> dict[str, str]:
        """Return the outage start times in their stored form."""
        return {device_id: since.isoformat() for device_id, since in self._offline_since.items()}

    @callback
    def _update_offline_since(
        self, offline_now: list[OfflineDevice], stateless: set[str], now: datetime
    ) -> None:
        """Remember ongoing outages and forget those that are over.

        ``stateless`` holds devices whose entities have no state yet, which says
        nothing about whether they are back.
        """
        if self.hass.state is not CoreState.running:
            return
        remembered = {
            device_id: since
            for device_id, since in self._offline_since.items()
            if device_id in stateless
        }
        for device in offline_now:
            since = device.offline_since
            if since is not None and now - since >= timedelta(seconds=MIN_REMEMBERED_OUTAGE):
                remembered[device.device_id] = since
        if remembered != self._offline_since:
            self._offline_since = remembered
            self._store.async_delay_save(self._offline_since_data, SAVE_DELAY)

    @callback
    def async_setup_event_listeners(self) -> None:
        """Refresh promptly on relevant state and registry changes.

        The poll (``update_interval``) stays on as a backstop, but these
        listeners make detection effectively instant. The coordinator's
        built-in request-refresh debouncer coalesces bursts (e.g. all of a
        device's entities flipping at once), so a flood of state changes still
        results in at most one recompute per cooldown window.
        """

        @callback
        def _schedule_refresh() -> None:
            # async_request_refresh() is a coroutine; from a @callback we must
            # schedule it rather than call it un-awaited. The coordinator's
            # request-refresh debouncer coalesces the bursts these produce.
            self.config_entry.async_create_task(
                self.hass,
                self.async_request_refresh(),
                "offline_devices_event_refresh",
            )

        @callback
        def _force_refresh() -> None:
            # async_refresh() bypasses the debouncer cooldown entirely.  Use
            # this when we know the preceding debounced refresh ran too early
            # (before entity states existed) and the normal cooldown window
            # (REQUEST_REFRESH_DEFAULT_COOLDOWN = 10 s) would delay detection.
            self.config_entry.async_create_task(
                self.hass,
                self.async_refresh(),
                "offline_devices_force_refresh",
            )

        @callback
        def _on_state_change(event: Event) -> None:
            # Ignore state changes during startup: event listeners fire before all
            # integrations have loaded, so many entities are transiently unavailable.
            # The EVENT_HOMEASSISTANT_STARTED refresh in __init__.py covers that gap.
            if self.hass.state is not CoreState.running:
                return
            # Trigger when an entity toggles in/out of "unavailable" — the
            # primary signal that a device's reachability changed.
            old = event.data.get("old_state")
            new = event.data.get("new_state")
            old_unavailable = old is not None and old.state == STATE_UNAVAILABLE
            new_unavailable = new is not None and new.state == STATE_UNAVAILABLE
            if old_unavailable != new_unavailable:
                if old is None and new_unavailable and self.hass.state is CoreState.running:
                    # A brand-new entity appeared straight into "unavailable"
                    # while HA is fully running — the normal path when a config
                    # entry is re-enabled while its device is offline.  Bypass
                    # the debouncer so the device is reported without delay.
                    # Guard: during startup every entity initialises with
                    # old=None, so _force_refresh() would fire for hundreds of
                    # entities and flood the coordinator with compute scans.
                    # The post-start refresh in __init__.py covers that case.
                    _force_refresh()
                else:
                    _schedule_refresh()
                return
            # Also trigger when a switch flips on/off: privacy-mode switches
            # affect offline detection without ever going through "unavailable".
            entity_id = event.data.get("entity_id", "")
            if entity_id.startswith("switch."):
                old_state = old.state if old is not None else None
                new_state = new.state if new is not None else None
                if old_state != new_state and {old_state, new_state} <= {"on", "off"}:
                    _schedule_refresh()

        @callback
        def _on_registry_change(_event: Event) -> None:
            # Devices/entities added, removed, enabled, relabelled, etc.
            # Skip during startup — the post-start refresh handles the final state.
            if self.hass.state is not CoreState.running:
                return
            _schedule_refresh()

        entry = self.config_entry
        entry.async_on_unload(self.hass.bus.async_listen(EVENT_STATE_CHANGED, _on_state_change))
        entry.async_on_unload(
            self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _on_registry_change)
        )
        entry.async_on_unload(
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _on_registry_change)
        )

    @property
    def _ignored_names(self) -> list[str]:
        """Return the configured list of ignored device-name substrings."""
        return self.config_entry.options.get(CONF_IGNORED_NAMES, DEFAULT_IGNORED_NAMES)

    @property
    def _ignored_labels(self) -> set[str]:
        """Return the configured set of device label ids to ignore."""
        return set(self.config_entry.options.get(CONF_IGNORED_LABELS, DEFAULT_IGNORED_LABELS))

    @property
    def _ignored_integrations(self) -> set[str]:
        """Return the configured set of integration domains to ignore."""
        return {
            domain.casefold()
            for domain in self.config_entry.options.get(
                CONF_IGNORED_INTEGRATIONS, DEFAULT_IGNORED_INTEGRATIONS
            )
            if domain
        }

    @property
    def _min_offline_age(self) -> int:
        """Return the global minimum unavailable age before a device is reported."""
        return self.config_entry.options.get(CONF_MIN_OFFLINE_AGE, DEFAULT_MIN_OFFLINE_AGE)

    def _effective_min_offline_age(
        self, integration_domains: tuple[str, ...], namespaces: tuple[str, ...]
    ) -> int:
        """Return the effective min_offline_age for a device.

        Checks per-protocol overrides first. Any override of -1 means
        'inherit the global setting'.
        """
        global_age = self._min_offline_age
        if DOMAIN_MATTER in namespaces or DOMAIN_MATTER in integration_domains:
            override = self.config_entry.options.get(
                CONF_MIN_OFFLINE_AGE_MATTER, DEFAULT_MIN_OFFLINE_AGE_MATTER
            )
        elif DOMAIN_ZHA in namespaces or DOMAIN_ZHA in integration_domains:
            override = self.config_entry.options.get(
                CONF_MIN_OFFLINE_AGE_ZHA, DEFAULT_MIN_OFFLINE_AGE_ZHA
            )
        elif DOMAIN_ZWAVE in namespaces or DOMAIN_ZWAVE in integration_domains:
            override = self.config_entry.options.get(
                CONF_MIN_OFFLINE_AGE_ZWAVE, DEFAULT_MIN_OFFLINE_AGE_ZWAVE
            )
        else:
            return global_age
        return override if override >= 0 else global_age

    def _integration_domains(self, device: dr.DeviceEntry) -> tuple[str, ...]:
        """Return all owning integration domains from the device's config entries."""
        entry = self.hass.config_entries.async_get_entry(device.config_entry_id)
        return (entry.domain,) if entry is not None else ()

    def _integration_domain(self, device: dr.DeviceEntry) -> str | None:
        """Return the preferred integration domain for links and reporting."""
        entry = self.hass.config_entries.async_get_entry(device.config_entry_id)
        return entry.domain if entry else None

    async def _async_update_data(self) -> OfflineReport:
        """Recompute the offline-device report from the registries and states."""
        return self._compute()

    def is_device_ignored(self, device: dr.DeviceEntry) -> bool:
        """Return True when the device matches any configured ignore rule.

        Covers labels and name substrings.  Integration-domain filtering is
        intentionally NOT done here: a device whose primary integration is
        ignored may still have entities from other integrations (e.g. an ESPHome
        device that is also tracked by openwrt_ubus).  Those secondary entities
        must still be able to report the device as offline.  The entity-level
        strip in _compute() already removes ignored-integration entities, and the
        ``if not entity_ids: continue`` guard skips devices that have no
        remaining entities — so pure-ignored-integration devices are handled
        without needing a device-level domain check here.
        """
        ignored_labels = self._ignored_labels
        if ignored_labels and (device.labels or set()) & ignored_labels:
            return True
        name = device.name_by_user or device.name or device.id
        if _is_ignored(name, self._ignored_names):
            return True
        return False

    def _is_entity_integration_ignored(
        self,
        entity_registry: er.EntityRegistry,
        entity_id: str,
        ignored_integrations: set[str],
    ) -> bool:
        """Return True when the entity's config entry domain is ignored."""
        entry = entity_registry.entities.get(entity_id)
        if entry is None or entry.config_entry_id is None:
            return False
        ce = self.hass.config_entries.async_get_entry(entry.config_entry_id)
        return ce is not None and ce.domain.casefold() in ignored_integrations

    def _compute(self) -> OfflineReport:
        """Find every device whose meaningful entities are all unavailable."""
        device_registry = dr.async_get(self.hass)
        entity_registry = er.async_get(self.hass)
        area_registry = ar.async_get(self.hass)
        entities_by_device = _meaningful_entities_by_device(entity_registry)
        relay_off_devices = _smart_bulb_relay_off_devices(self.hass, entity_registry)
        # Cache for DeviceOfflineBinarySensor.is_on — avoids re-walking the
        # full entity registry once per per-device sensor per coordinator refresh.
        self.entities_by_device = entities_by_device
        now = dt_util.utcnow()

        report = OfflineReport()
        stateless: set[str] = set()
        for device in device_registry.devices:
            if device.disabled_by is not None:
                continue
            # Skip helper / service devices; only physical devices can go offline.
            if device.entry_type is not None:
                continue
            # Skip devices whose primary integration was disabled by the user.
            # Secondary integrations (openwrt_ubus, netbox_asset_tag, …) may
            # still attach entities to the device and would otherwise produce
            # false positives.
            primary_entry_id = device.config_entry_id
            if primary_entry_id:
                primary_entry = self.hass.config_entries.async_get_entry(primary_entry_id)
                if primary_entry is not None and primary_entry.disabled_by is not None:
                    continue
            if self.is_device_ignored(device):
                continue

            entity_ids = entities_by_device.get(device.id)
            if not entity_ids:
                continue

            # Strip entities whose config entry belongs to an ignored
            # integration.  This prevents secondary integrations
            # (e.g. openwrt_ubus) from being the sole driver of an offline
            # report when the device's primary integration is disabled or
            # otherwise excluded.
            ignored_integrations = self._ignored_integrations
            if ignored_integrations:
                entity_ids = [
                    eid
                    for eid in entity_ids
                    if not self._is_entity_integration_ignored(
                        entity_registry, eid, ignored_integrations
                    )
                ]
                if not entity_ids:
                    continue

            states = [
                state
                for state in (self.hass.states.get(eid) for eid in entity_ids)
                if state is not None
            ]
            if not states:
                stateless.add(device.id)
                continue
            if not all(state.state == STATE_UNAVAILABLE for state in states):
                continue

            if _has_privacy_mode_on(self.hass, entity_registry, device.id):
                continue

            if device.id in relay_off_devices:
                continue

            area_name: str | None = None
            if device.area_id:
                area = area_registry.async_get_area(device.area_id)
                area_name = area.name if area else None

            name = device.name_by_user or device.name or device.id
            integration_domains = self._integration_domains(device)
            namespaces = tuple(sorted({identifier[0] for identifier in device.identifiers}))
            label_age = _label_min_offline_age(device.labels or set())
            effective_min_age = (
                label_age
                if label_age is not None
                else self._effective_min_offline_age(integration_domains, namespaces)
            )
            offline_since = max(
                (s.last_changed for s in states if s.last_changed is not None),
                default=None,
            )
            remembered = self._offline_since.get(device.id)
            if remembered is not None and (offline_since is None or remembered < offline_since):
                offline_since = remembered
            offline_device = OfflineDevice(
                device_id=device.id,
                name=name,
                area=area_name,
                namespaces=namespaces,
                integration=self._integration_domain(device),
                offline_since=offline_since,
            )
            # Always record the device as currently offline; the grace period
            # only gates whether it counts as *reported* offline below.
            report.offline_now.append(offline_device)
            if (
                effective_min_age > 0
                and offline_since is not None
                and now - offline_since < timedelta(seconds=effective_min_age)
            ):
                continue
            report.devices.append(offline_device)

        self._update_offline_since(report.offline_now, stateless, now)
        report.devices.sort(key=lambda device: device.name.casefold())
        report.offline_now.sort(key=lambda device: device.name.casefold())
        return report
