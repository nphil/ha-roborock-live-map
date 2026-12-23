"""Services and the low-latency WebSocket remote command.

Services take the vacuum's entity_id (it belongs to the core Roborock
integration; we resolve it to our runtime through the entity registry's
device link). Every map-affecting service re-reads the map afterwards so
cards show what the robot actually stored, and every command that changes what
the robot is doing is followed by a status read.

The WebSocket command roborock_live_map/remote drives RemoteSession and
always answers with the documented {"ok": bool, "latency_ms": float} shape
(plus "error" on failure); send_error is reserved for protocol problems
like an unknown entity.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from functools import partial
import logging
from typing import Any

from roborock.roborock_typing import RoborockCommand
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from . import raw_commands as raw
from .const import DOMAIN
from .entity import run_command
from .pending import ROOM_ORDER
from .room_plan import HOUSE_KEYS, ROOM_KEYS
from .run_state import resume_command
from .runtime import VacuumRuntime, all_runtimes, runtime_for_entity
from .schedules import ScheduleError, validate_schedule_input


_AFTER_EDIT_TIMEOUT = 15  # seconds per re-read after a split/merge
_LOGGER = logging.getLogger(__name__)


def _runtime_for_call(hass: HomeAssistant, call: ServiceCall) -> VacuumRuntime:
    """Resolve a service call's entity_id to a vacuum runtime."""
    entity_id = call.data["entity_id"]
    runtime = runtime_for_entity(hass, entity_id)
    if runtime is None:
        raise ServiceValidationError(f"No Roborock vacuum found behind {entity_id}")
    return runtime


async def _after_command(runtime: VacuumRuntime) -> None:
    """Show what a command changed without waiting for the next poll."""
    await runtime.fast_map.async_refresh_status()


async def _send(runtime: VacuumRuntime, action: Awaitable[Any]) -> None:
    """Send one state-changing command and re-read the status."""
    await run_command(action, runtime.name())
    await _after_command(runtime)


async def _set_house_settings(hass: HomeAssistant, call: ServiceCall) -> None:
    runtime = _runtime_for_call(hass, call)
    changes = {key: call.data[key] for key in HOUSE_KEYS if key in call.data}
    await run_command(runtime.plan.async_set_house(changes), runtime.name())


async def _set_room(hass: HomeAssistant, call: ServiceCall) -> None:
    runtime = _runtime_for_call(hass, call)
    values = {key: call.data[key] for key in ROOM_KEYS if key in call.data}
    await run_command(
        runtime.plan.async_set_room(call.data["segment"], values), runtime.name()
    )


async def _set_room_settings(hass: HomeAssistant, call: ServiceCall) -> None:
    runtime = _runtime_for_call(hass, call)
    await run_command(runtime.plan.async_set_rooms(call.data["rooms"]), runtime.name())


async def _set_room_order(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    runtime = _runtime_for_call(hass, call)
    result = await run_command(
        runtime.pending.submit(ROOM_ORDER, call.data["rooms"]), runtime.name()
    )
    if result == "applied":
        try:
            await runtime.fast_map.async_refresh()
        except Exception as err:  # noqa: BLE001 - the order itself is set
            _LOGGER.debug("Map refresh after room order failed: %s", err)
    return {"result": result}


async def _start(hass: HomeAssistant, call: ServiceCall) -> ServiceResponse:
    """Carry on with an unfinished clean, or start one."""
    runtime = _runtime_for_call(hass, call)
    properties = runtime.coordinator.properties_api
    await run_command(properties.status.refresh(), runtime.name())
    resume = resume_command(properties.status.in_cleaning)
    await _send(runtime, properties.command.send(resume or RoborockCommand.APP_START))
    return {"result": "resumed" if resume else "started"}


async def _clean_rooms(hass: HomeAssistant, call: ServiceCall) -> None:
    runtime = _runtime_for_call(hass, call)
    command = runtime.coordinator.properties_api.command
    await _send(runtime, raw.clean_rooms(command, call.data["segments"], call.data["repeat"]))


async def _clean_zones(hass: HomeAssistant, call: ServiceCall) -> None:
    runtime = _runtime_for_call(hass, call)
    command = runtime.coordinator.properties_api.command
    await _send(runtime, raw.clean_zones(command, call.data["zones"], call.data["repeat"]))


async def _go_to(hass: HomeAssistant, call: ServiceCall) -> None:
    runtime = _runtime_for_call(hass, call)
    command = runtime.coordinator.properties_api.command
    await _send(runtime, raw.go_to(command, call.data["x"], call.data["y"]))


async def _save_limits(hass: HomeAssistant, call: ServiceCall) -> None:
    runtime = _runtime_for_call(hass, call)
    data = call.data
    await run_command(
        raw.save_limits(
            runtime.coordinator.properties_api.command,
            data["no_go"],
            data["walls"],
            data["no_mop"],
        ),
        runtime.name(),
    )
    try:
        await runtime.fast_map.async_refresh()
    except Exception as err:  # noqa: BLE001 - the limits are saved
        _LOGGER.debug("Map refresh after saving limits failed: %s", err)


async def _split_room(hass: HomeAssistant, call: ServiceCall) -> None:
    runtime = _runtime_for_call(hass, call)
    data = call.data
    await run_command(
        raw.split_room(
            runtime.coordinator.properties_api.command,
            int(data["segment"]),
            round(data["x0"]),
            round(data["y0"]),
            round(data["x1"]),
            round(data["y1"]),
        ),
        runtime.name(),
    )
    await _after_map_edit(runtime)


async def _merge_rooms(hass: HomeAssistant, call: ServiceCall) -> None:
    runtime = _runtime_for_call(hass, call)
    segments = [int(segment) for segment in call.data["segments"]]
    if len(segments) != 2:
        raise ServiceValidationError("merge_rooms needs exactly two segments")
    await run_command(
        raw.merge_rooms(runtime.coordinator.properties_api.command, segments[0], segments[1]),
        runtime.name(),
    )
    await _after_map_edit(runtime)


async def _after_map_edit(runtime: VacuumRuntime) -> None:
    """Re-read everything a room edit can change: rooms, map, raw settings.

    Each step is bounded: the edit has already succeeded, and a slow re-read
    must not leave the dashboard waiting (a merge once stalled here for >90 s).
    """
    steps = (
        ("rooms", runtime.coordinator.properties_api.rooms.refresh()),
        ("map", runtime.fast_map.async_refresh()),
        ("settings", runtime.settings.async_refresh()),
    )
    for label, step in steps:
        try:
            async with asyncio.timeout(_AFTER_EDIT_TIMEOUT):
                await step
        except Exception as err:  # noqa: BLE001 - the edit itself succeeded
            _LOGGER.debug("%s refresh after map edit failed: %s", label, err)
    await runtime.coordinator.async_request_refresh()


_ENTITY_FIELD = {
    vol.Required("entity_id"): cv.entity_id,
}

_REPEAT = vol.All(vol.Coerce(int), vol.Range(min=1, max=3))
_SEGMENT = vol.Coerce(int)
# Robot coordinates are integer millimetres.
_MILLIMETRES = vol.All(vol.Coerce(float), round)


def _rows(length: int) -> vol.All:
    """A list of coordinate lists of one length."""
    return vol.All(cv.ensure_list, [vol.All([_MILLIMETRES], vol.Length(min=length, max=length))])


# One room's exceptions; a value that is absent or null follows the house.
_ROOM_FIELDS = {
    vol.Required("segment"): _SEGMENT,
    **{vol.Optional(key): vol.Any(None, cv.string) for key in ("fan_speed", "water", "route")},
    vol.Optional("repeat"): vol.Any(None, _REPEAT),
}

SET_HOUSE_SETTINGS_SCHEMA = vol.All(
    vol.Schema({**_ENTITY_FIELD, **{vol.Optional(key): cv.string for key in HOUSE_KEYS}}),
    cv.has_at_least_one_key(*HOUSE_KEYS),
)

SET_ROOM_SCHEMA = vol.Schema({**_ENTITY_FIELD, **_ROOM_FIELDS})

SET_ROOM_SETTINGS_SCHEMA = vol.Schema(
    {
        **_ENTITY_FIELD,
        vol.Required("rooms"): vol.All(cv.ensure_list, [vol.Schema(_ROOM_FIELDS)]),
    }
)

SET_ROOM_ORDER_SCHEMA = vol.Schema(
    {
        **_ENTITY_FIELD,
        vol.Required("rooms"): vol.All(cv.ensure_list, [_SEGMENT]),
    }
)

START_SCHEMA = vol.Schema(_ENTITY_FIELD)

CLEAN_ROOMS_SCHEMA = vol.Schema(
    {
        **_ENTITY_FIELD,
        vol.Required("segments"): vol.All(cv.ensure_list, [_SEGMENT], vol.Length(min=1)),
        vol.Optional("repeat", default=1): _REPEAT,
    }
)

CLEAN_ZONES_SCHEMA = vol.Schema(
    {
        **_ENTITY_FIELD,
        vol.Required("zones"): vol.All(_rows(4), vol.Length(min=1, max=5)),
        vol.Optional("repeat", default=1): _REPEAT,
    }
)

GO_TO_SCHEMA = vol.Schema(
    {**_ENTITY_FIELD, vol.Required("x"): _MILLIMETRES, vol.Required("y"): _MILLIMETRES}
)

_MAX_LIMIT_POINTS = 68


def _limit_points(data: dict[str, Any]) -> dict[str, Any]:
    points = 4 * (len(data["no_go"]) + len(data["no_mop"])) + 2 * len(data["walls"])
    if points > _MAX_LIMIT_POINTS:
        raise vol.Invalid(
            f"too many limits: {points} corner points, the robot takes {_MAX_LIMIT_POINTS}"
        )
    return data


SAVE_LIMITS_SCHEMA = vol.All(
    vol.Schema(
        {
            **_ENTITY_FIELD,
            vol.Required("no_go"): _rows(8),
            vol.Required("walls"): _rows(4),
            vol.Required("no_mop"): _rows(8),
        }
    ),
    _limit_points,
)

SPLIT_ROOM_SCHEMA = vol.Schema(
    {
        **_ENTITY_FIELD,
        vol.Required("segment"): _SEGMENT,
        vol.Required("x0"): vol.Coerce(float),
        vol.Required("y0"): vol.Coerce(float),
        vol.Required("x1"): vol.Coerce(float),
        vol.Required("y1"): vol.Coerce(float),
    }
)

MERGE_ROOMS_SCHEMA = vol.Schema(
    {
        **_ENTITY_FIELD,
        vol.Required("segments"): vol.All(cv.ensure_list, [_SEGMENT]),
    }
)

# name -> (schema, handler, whether it can answer)
_SERVICES = {
    "set_house_settings": (SET_HOUSE_SETTINGS_SCHEMA, _set_house_settings, SupportsResponse.NONE),
    "set_room": (SET_ROOM_SCHEMA, _set_room, SupportsResponse.NONE),
    "set_room_settings": (SET_ROOM_SETTINGS_SCHEMA, _set_room_settings, SupportsResponse.NONE),
    "set_room_order": (SET_ROOM_ORDER_SCHEMA, _set_room_order, SupportsResponse.OPTIONAL),
    "start": (START_SCHEMA, _start, SupportsResponse.OPTIONAL),
    "clean_rooms": (CLEAN_ROOMS_SCHEMA, _clean_rooms, SupportsResponse.NONE),
    "clean_zones": (CLEAN_ZONES_SCHEMA, _clean_zones, SupportsResponse.NONE),
    "go_to": (GO_TO_SCHEMA, _go_to, SupportsResponse.NONE),
    "save_limits": (SAVE_LIMITS_SCHEMA, _save_limits, SupportsResponse.NONE),
    "split_room": (SPLIT_ROOM_SCHEMA, _split_room, SupportsResponse.NONE),
    "merge_rooms": (MERGE_ROOMS_SCHEMA, _merge_rooms, SupportsResponse.NONE),
}


@callback
def async_setup_services(hass: HomeAssistant) -> callback:
    """Register every service; returns the function that removes them."""

    async def refresh_map(_call: ServiceCall) -> None:
        # Map edits (no-go zones, walls) land on the robot at once, but while
        # it is docked the core integration re-reads the map only every few
        # minutes.
        for runtime in all_runtimes(hass):
            await runtime.fast_map.async_refresh()

    hass.services.async_register(DOMAIN, "refresh_map", refresh_map)
    for name, (schema, handler, supports_response) in _SERVICES.items():
        # HA calls service handlers with the call only; the handlers also need hass.
        hass.services.async_register(
            DOMAIN,
            name,
            partial(handler, hass),
            schema=schema,
            supports_response=supports_response,
        )

    @callback
    def _remove() -> None:
        hass.services.async_remove(DOMAIN, "refresh_map")
        for name in _SERVICES:
            hass.services.async_remove(DOMAIN, name)

    return _remove


@callback
def async_register_remote_command(hass: HomeAssistant) -> None:
    """Register the roborock_live_map/remote WebSocket command (once)."""

    @websocket_api.websocket_command(
        {
            vol.Required("type"): "roborock_live_map/remote",
            vol.Required("entity_id"): cv.entity_id,
            vol.Required("action"): vol.In(["start", "move", "stop"]),
            vol.Optional("velocity", default=0.0): vol.Coerce(float),
            vol.Optional("omega", default=0.0): vol.Coerce(float),
        }
    )
    @websocket_api.async_response
    async def handle_remote(
        hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Drive one remote-control action and report its latency."""
        runtime = runtime_for_entity(hass, msg["entity_id"])
        if runtime is None:
            connection.send_error(
                msg["id"], "not_found", f"No Roborock vacuum behind {msg['entity_id']}"
            )
            return
        result = await runtime.remote.handle(msg["action"], msg["velocity"], msg["omega"])
        connection.send_result(msg["id"], result)

    websocket_api.async_register_command(hass, handle_remote)


def _schedule_validator(raw: Any) -> dict[str, Any]:
    """Schema validator that keeps the specific message of a bad schedule."""
    try:
        return validate_schedule_input(raw)
    except ValueError as err:
        raise vol.Invalid(str(err)) from err


@callback
def async_register_schedule_commands(hass: HomeAssistant) -> None:
    """Register the roborock_live_map/schedules/* WebSocket commands (once).

    list and capabilities are readable by any authenticated user; save, delete
    and set_enabled need an admin.
    """

    def _runtime(connection, msg) -> VacuumRuntime | None:
        runtime = runtime_for_entity(hass, msg["entity_id"])
        if runtime is None:
            connection.send_error(
                msg["id"], "not_found", f"No Roborock vacuum behind {msg['entity_id']}"
            )
        return runtime

    @websocket_api.websocket_command(
        {
            vol.Required("type"): "roborock_live_map/schedules/list",
            vol.Required("entity_id"): cv.entity_id,
        }
    )
    @callback
    def handle_list(
        hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Return every schedule for the vacuum."""
        if (runtime := _runtime(connection, msg)) is not None:
            connection.send_result(msg["id"], runtime.schedules.async_list())

    @websocket_api.websocket_command(
        {
            vol.Required("type"): "roborock_live_map/schedules/capabilities",
            vol.Required("entity_id"): cv.entity_id,
        }
    )
    @callback
    def handle_capabilities(
        hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Answer {"modes", "fan_speeds", "mop_intensities"} read from the live robot.

        Fails with ``unavailable`` (and says which control) when the robot's
        entities cannot be read; nothing is guessed.
        """
        if (runtime := _runtime(connection, msg)) is None:
            return
        try:
            capabilities = runtime.schedules.async_capabilities()
        except ScheduleError as err:
            connection.send_error(msg["id"], err.code, str(err))
            return
        connection.send_result(msg["id"], capabilities)

    @websocket_api.websocket_command(
        {
            vol.Required("type"): "roborock_live_map/schedules/save",
            vol.Required("entity_id"): cv.entity_id,
            vol.Required("schedule"): _schedule_validator,
        }
    )
    @websocket_api.require_admin
    @websocket_api.async_response
    async def handle_save(
        hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Create or update a schedule; answers with the saved schedule."""
        if (runtime := _runtime(connection, msg)) is None:
            return
        try:
            saved = await runtime.schedules.async_save(msg["schedule"])
        except ScheduleError as err:
            connection.send_error(msg["id"], err.code, str(err))
            return
        connection.send_result(msg["id"], saved)

    @websocket_api.websocket_command(
        {
            vol.Required("type"): "roborock_live_map/schedules/delete",
            vol.Required("entity_id"): cv.entity_id,
            vol.Required("schedule_id"): vol.All(str, vol.Length(min=1, max=64)),
        }
    )
    @websocket_api.require_admin
    @websocket_api.async_response
    async def handle_delete(
        hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Delete a schedule by schedule_id (``id`` is the WS message id); answers {"success": true}."""
        if (runtime := _runtime(connection, msg)) is None:
            return
        try:
            await runtime.schedules.async_delete(msg["schedule_id"])
        except ScheduleError as err:
            connection.send_error(msg["id"], err.code, str(err))
            return
        connection.send_result(msg["id"], {"success": True})

    @websocket_api.websocket_command(
        {
            vol.Required("type"): "roborock_live_map/schedules/set_enabled",
            vol.Required("entity_id"): cv.entity_id,
            vol.Required("schedule_id"): vol.All(str, vol.Length(min=1, max=64)),
            vol.Required("enabled"): bool,
        }
    )
    @websocket_api.require_admin
    @websocket_api.async_response
    async def handle_set_enabled(
        hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
    ) -> None:
        """Atomically switch one schedule on or off; answers the updated schedule."""
        if (runtime := _runtime(connection, msg)) is None:
            return
        try:
            saved = await runtime.schedules.async_set_enabled(msg["schedule_id"], msg["enabled"])
        except ScheduleError as err:
            connection.send_error(msg["id"], err.code, str(err))
            return
        connection.send_result(msg["id"], saved)

    for handler in (
        handle_list,
        handle_capabilities,
        handle_save,
        handle_delete,
        handle_set_enabled,
    ):
        websocket_api.async_register_command(hass, handler)
