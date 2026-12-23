"""Shared base for Roborock Live Map entities.

Entities here attach to the core Roborock integration's existing device rather
than declaring one. Device identifiers are scoped per config entry, so an entity
that declared the Roborock identifier through device_info would get a second
copy of the vacuum's device under this integration. Setting device_entry and
leaving device_info unset links to the real device instead.
"""

from __future__ import annotations

from collections.abc import Awaitable
import logging
from typing import Any, TypeVar

from roborock.exceptions import (
    RoborockConnectionException,
    RoborockException,
    RoborockInvalidStatus,
    RoborockTimeout,
)
from roborock.mqtt.session import MqttSessionException

from homeassistant.components.roborock.coordinator import RoborockDataUpdateCoordinator
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import CoordinatorEntity

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")


def _identifiers(info: Any) -> set[tuple[str, str]]:
    """The identifiers of a core DeviceInfo, a TypedDict before 2026.11 and a dataclass since."""
    identifiers = getattr(info, "identifiers", None)
    return identifiers if identifiers is not None else info["identifiers"]


def roborock_device(
    hass: HomeAssistant, coordinator: RoborockDataUpdateCoordinator, roborock_entry_id: str
) -> dr.DeviceEntry | None:
    """The core Roborock integration's device for this coordinator's vacuum."""
    identifier = next(iter(_identifiers(coordinator.device_info)))
    return dr.async_get(hass).async_get_device_by_identifier(identifier, roborock_entry_id)


def roborock_dock_device(
    hass: HomeAssistant, coordinator: RoborockDataUpdateCoordinator, roborock_entry_id: str
) -> dr.DeviceEntry | None:
    """The core Roborock integration's device for this coordinator's dock.

    Mirrors roborock_device() but for the synthesized "<name> Dock" device the
    core coordinator creates alongside the vacuum (coordinator.dock_device_info).
    """
    identifier = next(iter(_identifiers(coordinator.dock_device_info)))
    return dr.async_get(hass).async_get_device_by_identifier(identifier, roborock_entry_id)

def current_map_content(coordinator: RoborockDataUpdateCoordinator) -> Any | None:
    """The MapContent for the map the vacuum is currently using."""
    home = coordinator.properties_api.home
    if home is None or not home.home_map_content:
        return None
    current = coordinator.properties_api.maps.current_map
    if current is not None and current in home.home_map_content:
        return home.home_map_content[current]
    # Fall back to the only map when the current flag is not yet known.
    contents = list(home.home_map_content.values())
    return contents[0] if len(contents) == 1 else None


def apply_room_names(coordinator: RoborockDataUpdateCoordinator, map_data: Any) -> None:
    """Name the parsed map's rooms from the vacuum's room mapping.

    The map blob carries segment ids only; names come from the rooms trait.
    Mutates map_data.rooms in place, the same way RoborockCustomMap did, so
    every consumer of the shared map data sees names.
    """
    if map_data is None or not map_data.rooms:
        return
    home = coordinator.properties_api.home
    rooms_trait = getattr(home, "_rooms_trait", None) if home is not None else None
    room_map = getattr(rooms_trait, "room_map", None) or {}
    for room in map_data.rooms.values():
        named = room_map.get(room.number)
        # A room made by split/merge has no account room behind it yet.
        room.name = named.name if named else f"Room {room.number}"


class RoborockLiveMapEntity(CoordinatorEntity[RoborockDataUpdateCoordinator]):
    """Coordinator entity linked to the core Roborock device."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: RoborockDataUpdateCoordinator,
        unique_id: str,
        device: dr.DeviceEntry | None,
    ) -> None:
        """Initialize the entity and link it to the vacuum's existing device."""
        super().__init__(coordinator)
        self._attr_unique_id = unique_id
        self.device_entry = device

    async def _run(self, action: Awaitable[_T]) -> _T:
        """Send a command for this entity; errors name the vacuum, not the dock."""
        vacuum = roborock_device(
            self.hass, self.coordinator, self.coordinator.config_entry.entry_id
        )
        return await run_command(action, robot_name(vacuum))

    @property
    def _command(self):
        """The raw V1 command trait for this vacuum."""
        return self.coordinator.properties_api.command

    @property
    def _map_content(self) -> Any | None:
        return current_map_content(self.coordinator)

    @property
    def _map_data(self) -> Any | None:
        content = self._map_content
        if content is None or content.map_data is None:
            return None
        apply_room_names(self.coordinator, content.map_data)
        return content.map_data


def robot_name(device: dr.DeviceEntry | None) -> str:
    """What the user calls this vacuum."""
    if device is None:
        return "The vacuum"
    return device.name_by_user or device.name or "The vacuum"


def is_unreachable(err: RoborockException) -> bool:
    """Whether the robot never answered, as opposed to saying no."""
    return (
        isinstance(err, (RoborockTimeout, RoborockConnectionException, MqttSessionException))
        or isinstance(err.__cause__, TimeoutError)
        or "No available connection" in str(err)
    )


def _robot_message(err: RoborockException) -> str:
    """The robot's own words for a refusal (V1 errors carry a code and a message)."""
    detail = err.args[0] if err.args else None
    if isinstance(detail, dict) and detail.get("message"):
        return str(detail["message"])
    return str(err)


async def run_command(action: Awaitable[_T], name: str) -> _T:
    """Await a robot command, turning protocol failures into a readable error."""
    try:
        return await action
    except RoborockException as err:
        _LOGGER.debug("Command to %s failed: %r", name, err)
        if isinstance(err, RoborockInvalidStatus):
            message = f"{name} can't do that while cleaning."
        elif is_unreachable(err):
            message = (
                f"{name} didn't answer. Nothing was changed as far as we know; "
                "try again in a moment."
            )
        else:
            message = f"{name} refused: {_robot_message(err)}"
        raise HomeAssistantError(message) from err


class RoborockSettingsEntity(RoborockLiveMapEntity):
    """Entity backed by the slow RawSettings store.

    Reads are synchronous off the store; the store's slow poll and every
    optimistic post-write update push state through the listener.
    """

    def __init__(
        self,
        coordinator: RoborockDataUpdateCoordinator,
        unique_id: str,
        device: dr.DeviceEntry | None,
        settings: Any,
    ) -> None:
        """Initialize the entity with its settings store."""
        super().__init__(coordinator, unique_id, device)
        self._settings = settings

    async def async_added_to_hass(self) -> None:
        """Subscribe to settings-store updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._settings.add_listener(self._handle_settings_update)
        )

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Opt in to in-place entity_id changes (Home Assistant 2026.11+).

        Nothing here is keyed on the entity_id; the listener is per entity object.
        """
        super().async_entity_id_changed(old_entity_id)

    @callback
    def _handle_settings_update(self) -> None:
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Available once the coordinator and the settings store have data."""
        return super().available and self._settings.loaded
