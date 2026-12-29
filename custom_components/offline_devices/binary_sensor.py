"""Binary sensor platform for the Offline Devices integration."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, EntityCategory
from homeassistant.core import CoreState, Event, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_MONITOR_SERVICE_DEVICES,
    DEFAULT_MONITOR_SERVICE_DEVICES,
    DOMAIN,
    SCOPES,
    STATE_UNAVAILABLE,
)
from .coordinator import OfflineDevicesCoordinator, _meaningful_entities_by_device
from .entity import SCOPE_ICONS, SCOPE_LABELS, OfflineDevicesEntity


def _says_unreachable(platform: str, state: State) -> bool:
    """Return True when a reachability check itself reports the device as down.

    Such an entity stays available, and so may the last known values next to it,
    so the device never looks unavailable.
    """
    if platform == "ping":
        return state.domain == "binary_sensor" and state.state == STATE_OFF
    if platform == "mmonit":
        return state.attributes.get("host_summary") == "Offline"
    return False


def _is_service_device(dev_reg: dr.DeviceRegistry, dev_entry: dr.AnyDeviceEntry) -> bool:
    """Return True for service devices.

    A child device (e.g. one channel of a relay) has no entry type of its own,
    so its parent decides.
    """
    if isinstance(dev_entry, dr.ChildDeviceEntry):
        parent = dev_reg.async_get(dev_entry.parent_device_id, include_child_devices=False)
        return parent is not None and parent.entry_type is not None
    return dev_entry.entry_type is not None


def _should_skip_device(
    dev_reg: dr.DeviceRegistry,
    dev_entry: dr.AnyDeviceEntry,
    *,
    monitor_service_devices: bool = False,
) -> bool:
    """Return True for devices that should not get a per-device reachable sensor."""
    if dev_entry.disabled_by is not None:
        return True
    return not monitor_service_devices and _is_service_device(dev_reg, dev_entry)


def _is_orphaned_device(dev_entry: dr.AnyDeviceEntry, entry_id: str) -> bool:
    """Return True when this config entry is the device's only remaining owner.

    Such a device's original integration has been *removed*: offline-devices
    is the config entry left owning it in the registry, so its per-device
    sensor should be evicted.  A merely *disabled* integration still owns the
    device (its entities are disabled, not removed), so disabling an
    integration does not make its devices look orphaned — their reachable
    sensors are preserved and simply read unavailable until it is re-enabled.
    """
    return dev_entry.config_entry_id == entry_id


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the offline-device problem binary sensors."""
    coordinator: OfflineDevicesCoordinator = hass.data[DOMAIN][entry.entry_id]

    # Scope-level aggregate sensors (all / zha / matter / zwave).
    async_add_entities(OfflineDevicesBinarySensor(coordinator, entry, scope) for scope in SCOPES)

    # Per-device sensors: one for every eligible HA device so automations can
    # reference them before a device has ever gone offline.
    monitor_service = entry.options.get(
        CONF_MONITOR_SERVICE_DEVICES, DEFAULT_MONITOR_SERVICE_DEVICES
    )
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    known_device_ids: set[str] = set()

    def _make_sensor(
        dev_entry: dr.AnyDeviceEntry,
        entities_map: dict[str, list[str]] | None = None,
    ) -> DeviceOfflineBinarySensor | None:
        """Return a sensor for dev_entry, or None if it should be skipped."""
        if _should_skip_device(dev_reg, dev_entry, monitor_service_devices=monitor_service):
            return None
        if dev_entry.id in known_device_ids:
            return None
        if entities_map is None:
            entities_map = _meaningful_entities_by_device(er.async_get(hass))
        if not entities_map.get(dev_entry.id):
            return None
        known_device_ids.add(dev_entry.id)
        return DeviceOfflineBinarySensor(coordinator, dev_entry)

    # Remove stale per-device sensor entries whose device no longer qualifies
    # (e.g. service devices when the monitor_service_devices option is off, or
    # orphaned devices whose primary integration has been removed entirely).
    # A device whose integration is only *disabled* is intentionally kept: its
    # config entry still owns the device, so it is not orphaned.
    for ent_entry in ent_reg.entities.get_entries_for_config_entry_id(entry.entry_id):
        if not ent_entry.unique_id.startswith(
            "offline_devices_"
        ) or not ent_entry.unique_id.endswith("_problem"):
            continue
        # Extract device_id from unique_id: "offline_devices_{device_id}_problem"
        device_id = ent_entry.unique_id[len("offline_devices_") : -len("_problem")]
        dev_entry = dev_reg.async_get(device_id)
        if (
            dev_entry is None
            or _should_skip_device(dev_reg, dev_entry, monitor_service_devices=monitor_service)
            or _is_orphaned_device(dev_entry, entry.entry_id)
        ):
            ent_reg.async_remove(ent_entry.entity_id)
            if isinstance(dev_entry, dr.DeviceEntry):
                dev_reg.async_update_device(dev_entry.id, remove_config_entry_id=entry.entry_id)

    # Also sweep the device registry for any external device that still lists
    # this config entry but should no longer have a per-device sensor (e.g.
    # the entity was already removed in a prior restart but the config-entry
    # association was never cleaned up, or the device was orphaned when its
    # primary integration was removed).
    # Skip the integration's own device (identifiers contain DOMAIN).
    for dev in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        if any(identifier[0] == DOMAIN for identifier in dev.identifiers):
            continue
        if _should_skip_device(
            dev_reg, dev, monitor_service_devices=monitor_service
        ) or _is_orphaned_device(dev, entry.entry_id):
            dev_reg.async_update_device(dev.id, remove_config_entry_id=entry.entry_id)

    initial_entities_map = _meaningful_entities_by_device(ent_reg)
    async_add_entities(
        sensor
        for dev in (*dev_reg.devices, *dev_reg.child_devices)
        if (sensor := _make_sensor(dev, initial_entities_map)) is not None
    )

    # Add sensors for devices that are registered after initial setup.
    @callback
    def _on_device_registry_updated(event: Event) -> None:
        if event.data.get("action") not in ("create", "update"):
            return
        device_id = event.data.get("device_id")
        if not device_id:
            return
        dev_entry = dev_reg.async_get(device_id)
        if dev_entry is None:
            return
        sensor = _make_sensor(dev_entry)
        if sensor is not None:
            async_add_entities([sensor])

    entry.async_on_unload(
        hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _on_device_registry_updated)
    )

    # When a config entry is re-enabled, HA fires dr.async_config_entry_disabled_by_changed
    # before er.async_config_entry_disabled_by_changed.  Because async_fire_internal runs
    # @callback listeners synchronously inline, _on_device_registry_updated fires while
    # entity registry entries still carry disabled_by=CONFIG_ENTRY — so
    # _meaningful_entities_by_device returns empty and _make_sensor bails out.
    #
    # Fix: also listen to entity registry updates.  When an entity's disabled_by is
    # cleared we schedule a deferred coroutine task so it runs after the current
    # synchronous batch (all sibling entities re-enabled) and the entity registry is
    # complete when _meaningful_entities_by_device is evaluated.
    @callback
    def _on_entity_registry_updated(event: Event) -> None:
        # During startup, config entries enable their entities en-masse; the
        # initial setup loop already covers all devices present at that point.
        # Only act once HA is fully running (manual re-enable via UI).
        if hass.state is not CoreState.running:
            return
        if event.data.get("action") != "update":
            return
        if "disabled_by" not in event.data.get("changes", {}):
            return
        entity_entry = ent_reg.async_get(event.data["entity_id"])
        if entity_entry is None or entity_entry.disabled_by is not None:
            return
        device_id = entity_entry.device_id
        if not device_id or device_id in known_device_ids:
            return
        dev_entry = dev_reg.async_get(device_id)
        if dev_entry is None:
            return

        async def _deferred_add() -> None:
            sensor = _make_sensor(dev_entry)
            if sensor is not None:
                async_add_entities([sensor])

        entry.async_create_task(hass, _deferred_add(), "offline_devices_deferred_per_device_sensor")

    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _on_entity_registry_updated)
    )


class OfflineDevicesBinarySensor(OfflineDevicesEntity, BinarySensorEntity):
    """Problem sensor that is on when any device in the scope is offline."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator, entry, scope) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, entry, scope)
        self._attr_unique_id = f"{entry.entry_id}_{scope}_problem"
        self._attr_name = SCOPE_LABELS.get(scope, scope)
        self._attr_icon = SCOPE_ICONS.get(scope)

    @property
    def is_on(self) -> bool:
        """Return True when at least one device in this scope is offline."""
        return self._count > 0

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Return details about the offline devices."""
        return self._build_attributes()


class DeviceOfflineBinarySensor(CoordinatorEntity[OfflineDevicesCoordinator], BinarySensorEntity):
    """Problem binary sensor linked to a physical HA device.

    Always present (off = healthy, on = offline) so automations can reference
    it before the device has ever gone offline.
    """

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_name = "Reachable"

    def __init__(
        self,
        coordinator: OfflineDevicesCoordinator,
        dev_entry: dr.AnyDeviceEntry,
    ) -> None:
        """Initialize the per-device problem sensor."""
        super().__init__(coordinator)
        self._device_id = dev_entry.id
        self._attr_unique_id = f"offline_devices_{dev_entry.id}_problem"
        # Link directly to the tracked device instead of copying its
        # identifiers/connections into DeviceInfo: a device now belongs to a
        # single config entry and no longer merges across integrations that
        # share identifiers (HA Core 2026.8, "single config entry per
        # device").
        self.device_entry = dev_entry

    @property
    def is_on(self) -> bool:
        """Return True when this device is currently reachable.

        A ping or M/Monit check on the device decides when it says the device is
        down. Otherwise the device is reachable unless all entities are
        unavailable.

        Checks raw entity states directly so that ignored devices (e.g. those
        labelled 'intermittent') still reflect their actual connectivity.
        Uses the coordinator's cached entities_by_device map to avoid re-walking
        the full entity registry once per sensor per coordinator refresh.
        """
        entity_ids = self.coordinator.entities_by_device.get(self._device_id, [])
        if not entity_ids:
            return True
        states = [s for eid in entity_ids if (s := self.hass.states.get(eid)) is not None]
        if not states:
            return True
        ent_reg = er.async_get(self.hass)
        if any(
            (ent_entry := ent_reg.async_get(state.entity_id)) is not None
            and _says_unreachable(ent_entry.platform, state)
            for state in states
        ):
            return False
        return not all(s.state == STATE_UNAVAILABLE for s in states)
