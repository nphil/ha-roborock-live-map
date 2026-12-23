"""Sensors: live map revision, room order, room settings, map backup.

The live map sensor stays deliberately tiny (map sequence + pose; paths and
grids are served over HTTP). Room order and map backup read the slow
RawSettings store; room names come from the core rooms trait. Room settings is
the room plan (see room_plan), whose option lists come from the status trait's
own mappings so they always match what this exact robot supports.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.roborock.coordinator import RoborockDataUpdateCoordinator
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .entity import RoborockLiveMapEntity, RoborockSettingsEntity
from .pending import ROOM_ORDER

PARALLEL_UPDATES = 0

_STATE_MAX = 250


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors for every vacuum."""
    async_add_entities(
        entity
        for runtime in config_entry.runtime_data
        for entity in (
            RoborockLiveMapSensor(runtime.coordinator, runtime.device),
            RoomOrderSensor(runtime),
            RoomSettingsSensor(runtime),
            MapBackupSensor(runtime),
        )
    )


class RoborockLiveMapSensor(RoborockLiveMapEntity, SensorEntity):
    """Tracks the live map revision so the 3D card knows when to refetch."""

    _attr_name = "Live map"
    _attr_icon = "mdi:cube-scan"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, coordinator: RoborockDataUpdateCoordinator, device: dr.DeviceEntry | None
    ) -> None:
        """Initialize the live map sensor."""
        super().__init__(coordinator, f"{coordinator.duid_slug}_live_map", device)

    @property
    def native_value(self) -> int | None:
        """Map sequence number, which advances as the map is re-scanned."""
        map_data = self._map_data
        if map_data is None:
            return None
        return map_data.additional_parameters.get("map_sequence")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Robot pose and a pointer to the full payload."""
        attributes: dict[str, Any] = {
            "data_url": f"/api/roborock_live_map/{self.coordinator.duid_slug}",
            "duid": self.coordinator.duid_slug,
        }
        map_data = self._map_data
        if map_data is None:
            return attributes

        position = map_data.vacuum_position
        if position is not None:
            attributes["position_x"] = position.x
            attributes["position_y"] = position.y
            if position.a is not None:
                attributes["angle"] = position.a
        if map_data.vacuum_room_name:
            attributes["room"] = map_data.vacuum_room_name

        obstacles = (map_data.obstacles or []) + (map_data.obstacles_with_photo or [])
        attributes["obstacle_count"] = len(obstacles)
        return attributes


def _room_names(coordinator: RoborockDataUpdateCoordinator) -> dict[int, str]:
    """Segment id -> room name, from the core rooms trait."""
    rooms = coordinator.properties_api.rooms
    room_map = getattr(rooms, "room_map", None) or {}
    return {segment: room.name for segment, room in room_map.items()}


class RoomOrderSensor(RoborockSettingsEntity, SensorEntity):
    """The custom room cleaning order, or Automatic when there is none."""

    _attr_name = "Room order"
    _attr_icon = "mdi:route"

    def __init__(self, runtime) -> None:
        """Initialize on the vacuum device."""
        super().__init__(
            runtime.coordinator,
            f"{runtime.coordinator.duid_slug}_room_order",
            runtime.device,
            runtime.settings,
        )
        self._pending = runtime.pending

    async def async_added_to_hass(self) -> None:
        """Also follow the order still waiting for the robot."""
        await super().async_added_to_hass()
        self.async_on_remove(self._pending.add_listener(self._handle_settings_update))

    @property
    def native_value(self) -> str:
        """Human summary, e.g. "Kitchen → Hallway", or "Automatic"."""
        order = self._settings.room_order
        if not order:
            return "Automatic"
        names = _room_names(self.coordinator)
        parts = [names.get(segment, f"Room {segment}") for segment in order]
        summary = " → ".join(parts)
        if len(summary) > _STATE_MAX:
            summary = summary[: _STATE_MAX - 1].rsplit(" ", 1)[0] + "…"
        return summary

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The raw order plus every room on the map (id/name), for cards."""
        names = _room_names(self.coordinator)
        attributes: dict[str, Any] = {
            "order": list(self._settings.room_order),
            "rooms": [{"id": segment, "name": name} for segment, name in sorted(names.items())],
        }
        waiting = self._pending.waiting(ROOM_ORDER)
        if waiting is not None:
            attributes["pending_order"] = list(waiting)
            attributes["pending_names"] = [
                names.get(segment, f"Room {segment}") for segment in waiting
            ]
        return attributes


class RoomSettingsSensor(RoborockLiveMapEntity, SensorEntity):
    """The room plan: how many rooms differ from the house settings."""

    _attr_name = "Room settings"
    _attr_icon = "mdi:tune-variant"
    _unrecorded_attributes = frozenset({"house", "rooms", "options"})

    def __init__(self, runtime) -> None:
        """Initialize on the vacuum device."""
        super().__init__(
            runtime.coordinator,
            f"{runtime.coordinator.duid_slug}_room_settings",
            runtime.device,
        )
        self._plan = runtime.plan

    async def async_added_to_hass(self) -> None:
        """Subscribe to plan changes."""
        await super().async_added_to_hass()
        self.async_on_remove(self._plan.add_listener(self._handle_plan_update))

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Opt in to in-place entity_id changes (Home Assistant 2026.11+)."""
        super().async_entity_id_changed(old_entity_id)

    @callback
    def _handle_plan_update(self) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Available once the plan has been read from the robot."""
        return super().available and self._plan.house is not None

    @property
    def native_value(self) -> int:
        """Number of rooms with their own settings."""
        return len(self._plan.rooms())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The house settings, per-room exceptions and every value on offer."""
        if self._plan.house is None:
            return {}
        attributes: dict[str, Any] = {
            "house": dict(self._plan.house),
            "rooms": self._plan.rooms(),
            "active": self._plan.active,
            "options": self._plan.options(),
        }
        if lost := self._plan.lost_rooms():
            attributes["lost_rooms"] = lost
        return attributes


class MapBackupSensor(RoborockSettingsEntity, SensorEntity):
    """When the single map backup slot was last written."""

    _attr_name = "Map backup"
    _attr_icon = "mdi:content-save"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, runtime) -> None:
        """Initialize on the vacuum device."""
        super().__init__(
            runtime.coordinator,
            f"{runtime.coordinator.duid_slug}_map_backup",
            runtime.device,
            runtime.settings,
        )

    @property
    def native_value(self) -> datetime | None:
        """Timestamp of the backup, or None when the slot is empty."""
        ts = self._settings.map_backup_ts
        if not ts:
            return None
        return datetime.fromtimestamp(int(ts), tz=dt_util.UTC)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The raw epoch seconds for cards that prefer numbers."""
        return {"backup_timestamp": self._settings.map_backup_ts}
