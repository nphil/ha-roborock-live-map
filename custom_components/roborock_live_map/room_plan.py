"""The room plan: house settings and per-room exceptions, held by this integration.

The robot's per-room table is only used while the robot's mode is "custom", is
all or nothing (a room left out gets the robot's own defaults), and every
preset mode, `vacuum.set_fan_speed` or the maker's app replaces what is
running. So the truth is kept here and written to the robot:

* without exceptions: the house settings as a preset mode, and an empty table;
* with exceptions: a table row for every room on the map, and custom mode.

Exceptions keep the room's name, so they follow it when the map renumbers its
rooms. A change made elsewhere while nothing is cleaning becomes the new house
setting. A change made during a clean, or by a schedule with settings of its
own, lasts until that run is over.

Writing the table mid-clean pauses the robot, so the pause is undone, quick
changes are written once, and nothing is written automatically while a clean is
active.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Coroutine
import copy
from datetime import datetime, timedelta
import logging
from typing import Any

from roborock.data.v1.v1_clean_modes import (
    CleaningMode,
    CleanRoutes,
    VacuumModes,
    WaterModes,
    get_cleaning_mode_options,
    get_cleaning_mode_parameters,
)
from roborock.data.v1.v1_code_mappings import RoborockStateCode
from roborock.exceptions import RoborockException
from roborock.roborock_typing import RoborockCommand

from homeassistant.components.roborock.coordinator import RoborockDataUpdateCoordinator
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util

from . import raw_commands as raw
from .entity import current_map_content
from .fast_map import FastMapRefresher
from .helpers import Listeners, Tasks, VacuumStore
from .run_state import resume_command, run_active, run_unfinished, table_write_pauses

_LOGGER = logging.getLogger(__name__)

HOUSE_KEYS = ("mode", "fan_speed", "water", "route")
ROOM_KEYS = ("fan_speed", "water", "route", "repeat")

# Row keys the robot echoes; `repeat` is accepted but never read back.
_ECHOED = ("segment", "fan_power", "water_box_mode", "mop_mode")

_EXTERNAL_DEBOUNCE = 10
_WRITE_DEBOUNCE = 1.5
_AFTER_RUN_DELAY = 5
_OVERRIDE_WAIT = 120
_RETRY_EVERY = timedelta(seconds=60)
_PAUSE_WITHIN = 8
_RESUME_WITHIN = 5
_AUTO_LIMIT = 5
_AUTO_WINDOW = timedelta(minutes=10)


class RoomPlan:
    """The plan of one vacuum and everything that keeps the robot on it."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: RoborockDataUpdateCoordinator,
        store: VacuumStore,
        watcher: FastMapRefresher,
        name: Callable[[], str],
    ) -> None:
        """Initialize from what the store holds."""
        self._hass = hass
        self._coordinator = coordinator
        self._store = store
        self._watcher = watcher
        self._name = name
        self._tasks = Tasks(hass)
        self._listeners = Listeners()
        self._lock = asyncio.Lock()
        self._learn_lock = asyncio.Lock()
        self._timers: dict[str, CALLBACK_TYPE] = {}
        self._auto_writes: deque[datetime] = deque()
        self._gave_up = False
        self._seen_reported: dict[str, int | None] | None = None
        self._seen_rooms: dict[int, str] | None = None
        self._saw_run = False

        data = store.data.get("plan") or {}
        #: {mode, fan_speed, water, route}; None until learned from the robot.
        self.house: dict[str, str] | None = data.get("house")
        # [{segment, name, lost?, fan_speed?, water?, route?, repeat?}]
        self._entries: list[dict[str, Any]] = data.get("rooms") or []
        # The table rows last known to be on the robot, `repeat` included.
        self._written: list[dict[str, int]] | None = data.get("written")
        self._override: bool = data.get("override", False)
        # The plan has to reach the robot: what it reports now does not count.
        self._dirty: bool = data.get("dirty", False)

    # --- the robot ------------------------------------------------------------

    @property
    def _status(self):
        return self._coordinator.properties_api.status

    @property
    def _command(self):
        return self._coordinator.properties_api.command

    def _current_rooms(self) -> dict[int, str]:
        """Segment -> name of every room, unnamed ones as "Room N"."""
        rooms = {
            int(segment): room.name
            for segment, room in (self._coordinator.properties_api.rooms.room_map or {}).items()
        }
        content = current_map_content(self._coordinator)
        if content is not None and content.map_data is not None:
            for number in content.map_data.rooms or {}:
                rooms.setdefault(number, f"Room {number}")
        return rooms

    def _reported(self) -> dict[str, int | None]:
        status = self._status
        return {
            key: None if value is None else int(value)
            for key, value in (
                ("fan_power", status.fan_power),
                ("water_box_mode", status.water_box_mode),
                ("mop_mode", status.mop_mode),
            )
        }

    # --- names and codes ------------------------------------------------------

    def _supported_modes(self) -> list[CleaningMode]:
        return get_cleaning_mode_options(self._status._device_features_trait)

    def _modes(self) -> list[str]:
        return [
            mode.value
            for mode in self._supported_modes()
            if mode not in (CleaningMode.CUSTOM, CleaningMode.SMART_MODE)
        ]

    def _preset(self, mode: str) -> dict[str, int]:
        """Motor parameters of a mode as the robot's maker defines them."""
        return get_cleaning_mode_parameters(
            CleaningMode(mode), self._status._device_features_trait
        )[0]

    def _mappings(self) -> dict[str, dict[int, str]]:
        """Code -> name of what can be set, per setting."""
        status = self._status
        return {
            key: {
                code: name
                for code, name in sorted((mapping or {}).items())
                if name not in ("custom", "smart_mode")
            }
            for key, mapping in (
                ("fan_speed", status.fan_speed_mapping),
                ("water", status.water_mode_mapping),
                ("route", status.mop_route_mapping),
            )
        }

    def _off_codes(self) -> dict[str, int | None]:
        modes = self._modes()
        return {
            "fan_speed": self._preset("mop")["fan_power"] if "mop" in modes else None,
            "water": self._preset("vacuum")["water_box_mode"] if "vacuum" in modes else None,
        }

    def _code(self, key: str, name: str | None, fallback: int) -> int:
        for code, known in self._mappings()[key].items():
            if known == name:
                return code
        return fallback

    def options(self) -> dict[str, list[Any]]:
        """Every value the robot takes, weakest first."""
        return {
            "mode": self._modes(),
            **{key: list(mapping.values()) for key, mapping in self._mappings().items()},
            "repeat": [1, 2, 3],
        }

    def _house_motor(self) -> dict[str, int]:
        """The house settings as SET_CLEAN_MOTOR_MODE parameters."""
        house = self.house
        mode = house["mode"]
        preset = self._preset(mode)
        motor = dict(preset)
        if mode != "mop":
            motor["fan_power"] = self._code("fan_speed", house["fan_speed"], preset["fan_power"])
        if mode != "vacuum":
            motor["water_box_mode"] = self._code("water", house["water"], preset["water_box_mode"])
            if "mop_mode" in preset:
                motor["mop_mode"] = self._code("route", house["route"], preset["mop_mode"])
        return motor

    def _rows(self, rooms: dict[int, str]) -> list[dict[str, int]]:
        """The table: every room, with its exceptions filling in the house settings."""
        mode = self.house["mode"]
        base = self._house_motor()
        off = self._off_codes()
        placed = {entry["segment"]: entry for entry in self._placed()}
        rows = []
        for segment in sorted(rooms):
            entry = placed.get(segment, {})
            fan, water = base["fan_power"], base["water_box_mode"]
            route = base.get("mop_mode", CleanRoutes.STANDARD.code)
            if mode != "mop":
                fan = self._code("fan_speed", entry.get("fan_speed"), fan)
            if mode != "vacuum":
                water = self._code("water", entry.get("water"), water)
                route = self._code("route", entry.get("route"), route)
            # A vacuum-only house keeps suction, a mop-only one keeps water; and
            # a room with both off would not be cleaned at all.
            if mode == "vacuum" and fan == off["fan_speed"]:
                fan = base["fan_power"]
            if mode == "mop" and water == off["water"]:
                water = base["water_box_mode"]
            if fan == off["fan_speed"] and water == off["water"]:
                fan, water = base["fan_power"], base["water_box_mode"]
            rows.append(
                {
                    "segment": segment,
                    "fan_power": fan,
                    "water_box_mode": water,
                    "mop_mode": route,
                    "repeat": entry.get("repeat", 1),
                }
            )
        return rows

    def _expected(self) -> dict[str, int]:
        """What the robot should report while nothing is cleaning."""
        return self._preset(CleaningMode.CUSTOM) if self._placed() else self._house_motor()

    def _matches(self, expected: dict[str, int]) -> bool:
        reported = self._reported()
        if self._placed():
            return all(reported[key] == expected[key] for key in ("fan_power", "water_box_mode"))
        water_off = expected["water_box_mode"] == self._off_codes()["water"]
        return all(
            reported[key] == value
            for key, value in expected.items()
            if not (key == "mop_mode" and water_off)
        )

    @property
    def active(self) -> bool:
        """Whether the robot is in custom mode, so the table is in use."""
        reported = self._reported()
        return (
            reported["fan_power"] == VacuumModes.CUSTOMIZED.code
            or reported["water_box_mode"] == WaterModes.CUSTOMIZED.code
            or reported["mop_mode"] == CleanRoutes.CUSTOMIZED.code
        )

    def _adopt(self, house: dict[str, str]) -> dict[str, str]:
        """House settings after what the robot reports now; custom values say nothing."""
        reported = self._reported()
        names = self._mappings()
        off = self._off_codes()
        new = dict(house)
        vacuums, mops = house["mode"] != "mop", house["mode"] != "vacuum"
        if (name := names["fan_speed"].get(reported["fan_power"])) is not None:
            vacuums = reported["fan_power"] != off["fan_speed"]
            if vacuums:
                new["fan_speed"] = name
        if (name := names["water"].get(reported["water_box_mode"])) is not None:
            mops = reported["water_box_mode"] != off["water"]
            if mops:
                new["water"] = name
        if mops and (name := names["route"].get(reported["mop_mode"])) is not None:
            new["route"] = name
        mode = (
            "vac_and_mop" if vacuums and mops else "vacuum" if vacuums else "mop" if mops else None
        )
        if mode in self._modes():
            new["mode"] = mode
        return new

    # --- exceptions -----------------------------------------------------------

    def _placed(self) -> list[dict[str, Any]]:
        return [entry for entry in self._entries if not entry.get("lost")]

    def _place(self, rooms: dict[int, str]) -> bool:
        """Follow renumbered and renamed rooms; True when anything moved."""
        before = copy.deepcopy(self._entries)
        for entry in self._entries:
            segment, name = entry["segment"], entry["name"]
            if rooms.get(segment) == name:
                entry.pop("lost", None)
                continue
            named = [number for number, known in rooms.items() if known == name]
            if len(named) == 1:
                entry["segment"] = named[0]
                entry.pop("lost", None)
            elif not named and segment in rooms:
                entry["name"] = rooms[segment]
                entry.pop("lost", None)
            else:
                entry["lost"] = True
        return self._entries != before

    def rooms(self) -> dict[str, dict[str, Any]]:
        """The rooms with exceptions, only the keys that are set."""
        return {
            str(entry["segment"]): {
                "name": entry["name"],
                **{key: entry[key] for key in ROOM_KEYS if key in entry},
            }
            for entry in self._placed()
        }

    def lost_rooms(self) -> list[str]:
        """Names whose exceptions no room on the map can be given."""
        return [entry["name"] for entry in self._entries if entry.get("lost")]

    # --- storage and listeners ------------------------------------------------

    def add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Be told when the plan changes."""
        return self._listeners.add(listener)

    async def _async_save(self) -> None:
        self._store.data["plan"] = {
            "house": self.house,
            "rooms": self._entries,
            "written": self._written,
            "override": self._override,
            "dirty": self._dirty,
        }
        await self._store.async_save()
        self._listeners.notify()

    @callback
    def _save_soon(self) -> None:
        self._tasks.spawn(self._async_save(), "plan_save")

    async def _async_owe(self) -> None:
        """Remember that the plan still has to be written."""
        if not self._dirty:
            self._dirty = True
            await self._async_save()

    # --- timers ---------------------------------------------------------------

    @callback
    def _later(
        self, key: str, seconds: float, job: Callable[[], Coroutine[Any, Any, None]]
    ) -> None:
        self._cancel(key)

        @callback
        def _fire(_now: datetime) -> None:
            self._timers.pop(key, None)
            self._tasks.spawn(job(), f"plan_{key}")

        self._timers[key] = async_call_later(self._hass, seconds, _fire)

    @callback
    def _cancel(self, key: str) -> None:
        if (cancel := self._timers.pop(key, None)) is not None:
            cancel()

    # --- lifecycle ------------------------------------------------------------

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Watch the robot; returns the function that stops it."""
        unsubscribe = [
            self._watcher.status_listeners.add(self._on_status),
            self._watcher.run_finished.add(self._on_run_finished),
            async_track_time_interval(self._hass, self._on_interval, _RETRY_EVERY),
        ]

        @callback
        def _stop() -> None:
            for remove in unsubscribe:
                remove()
            for key in list(self._timers):
                self._cancel(key)
            self._tasks.cancel()

        return _stop

    async def async_sync(self) -> None:
        """At startup and while something is owed: learn the plan, then settle it."""
        try:
            await self._async_learn()
        except RoborockException as err:
            _LOGGER.debug("Room plan of %s not learned yet: %s", self._name(), err)
            return
        if self._override:
            if run_active(self._status) or run_unfinished(self._status):
                self._saw_run = True
            elif "override" not in self._timers:
                await self._async_end_override()
                return
        if self._dirty:
            await self._async_reconcile()
        else:
            self._seen_reported = None
            self._on_status()

    async def _async_learn(self) -> None:
        """First run: take the house settings and exceptions from the robot."""
        async with self._learn_lock:
            if self.house is not None:
                return
            await self._status.refresh()
            if self._status.fan_power is None:
                raise RoborockException("the robot has not reported its settings yet")
            echo = await raw.get_room_settings_raw(self._command)
            rooms = self._current_rooms()
            preset = self._preset("vac_and_mop")
            names = self._mappings()
            self.house = self._adopt(
                {
                    "mode": "vac_and_mop",
                    "fan_speed": names["fan_speed"][preset["fan_power"]],
                    "water": names["water"][preset["water_box_mode"]],
                    "route": names["route"].get(
                        preset.get("mop_mode"), CleanRoutes.STANDARD.display_name
                    ),
                }
            )
            self._entries = self._exceptions_in(echo, rooms)
            self._dirty = True
            await self._async_save()

    def _exceptions_in(
        self, echo: list[dict[str, Any]], rooms: dict[int, str]
    ) -> list[dict[str, Any]]:
        """The table rows that differ from the house settings."""
        if CleaningMode.CUSTOM not in self._supported_modes():
            return []
        effective = self._house_motor()
        entries = []
        for row in echo:
            segment = row.get("segment")
            if segment is None:
                continue
            values = {}
            for key, field in (
                ("fan_speed", "fan_power"),
                ("water", "water_box_mode"),
                ("route", "mop_mode"),
            ):
                code = row.get(field)
                name = self._mappings()[key].get(code)
                if name is not None and code != effective.get(field) and name != self.house[key]:
                    values[key] = name
            if values:
                entries.append(
                    {"segment": segment, "name": rooms.get(segment, f"Room {segment}"), **values}
                )
        return entries

    # --- what the robot does ----------------------------------------------------

    @callback
    def _on_status(self) -> None:
        if self._override and run_active(self._status):
            self._saw_run = True
            self._cancel("override")
        if self.house is None:
            return
        rooms = self._current_rooms()
        if rooms and rooms != self._seen_rooms:
            self._seen_rooms = rooms
            moved = self._place(rooms)
            if moved:
                self._save_soon()
            if self._entries:
                self._tasks.spawn(self._async_reconcile(), "plan_rooms")
        reported = self._reported()
        if reported == self._seen_reported or reported["fan_power"] is None:
            return
        self._seen_reported = reported
        if self._matches(self._expected()):
            self._cancel("external")
        elif self._override or run_active(self._status):
            # Changed for this run only: the plan returns when it is over.
            if not self._dirty:
                self._dirty = True
                self._save_soon()
        else:
            self._later("external", _EXTERNAL_DEBOUNCE, self._async_reconcile)

    @callback
    def _on_run_finished(self, _started: datetime) -> None:
        if self._override:
            if not self._saw_run:
                return  # the run that override is waiting for has not started
            self._override = False
        self._dirty = True
        self._save_soon()
        self._later("after_run", _AFTER_RUN_DELAY, self._async_reconcile)

    @callback
    def _on_interval(self, _now: datetime) -> None:
        if self.house is None or (
            self._dirty and not self._override and not run_active(self._status)
        ):
            self._tasks.spawn(self.async_sync(), "plan_retry")

    async def _async_reconcile(self) -> None:
        """Bring the plan and the robot together without being asked."""
        async with self._lock:
            if self.house is None:
                return
            try:
                await self._async_write(automatic=True)
            except RoborockException as err:
                _LOGGER.debug("Room plan of %s not written: %s", self._name(), err)

    # --- temporary settings (schedules) -------------------------------------------

    @callback
    def temporary(self) -> None:
        """Leave the robot's settings alone until the run that is about to start ends."""
        self._override, self._saw_run = True, False
        self._cancel("external")
        self._cancel("after_run")
        self._save_soon()
        self._later("override", _OVERRIDE_WAIT, self._async_override_expired)

    async def _async_override_expired(self) -> None:
        if self._override and not self._saw_run:
            await self._async_end_override()

    async def _async_end_override(self) -> None:
        self._override, self._dirty = False, True
        await self._async_save()
        await self._async_reconcile()

    # --- writing --------------------------------------------------------------

    def _table_is(self, echo: list[dict[str, Any]], rows: list[dict[str, int]]) -> bool:
        """Whether the robot already holds these rows, `repeat` as last written."""

        def _echoed(table: list[dict[str, Any]]) -> set[tuple]:
            return {tuple(row.get(key) for key in _ECHOED) for row in table}

        if _echoed(echo) != _echoed(rows):
            return False
        repeats = {row["segment"]: row["repeat"] for row in rows}
        if self._written is None:
            return all(repeat == 1 for repeat in repeats.values())
        return {row["segment"]: row["repeat"] for row in self._written} == repeats

    async def _async_write(self, *, automatic: bool = False) -> None:
        """Make the robot match the plan, writing only what differs. Lock held.

        Automatic writes adopt changes made elsewhere first, and do nothing
        while a clean is active or a schedule's own settings are in place.
        """
        status = self._status
        await status.refresh()
        rooms = self._current_rooms()
        if rooms:
            self._place(rooms)
        if automatic:
            differs = not self._matches(self._expected())
            if self._override or run_active(status):
                if differs:
                    await self._async_owe()
                return
            if differs and not self._dirty:
                self.house = self._adopt(self.house)
                await self._async_save()
        placed = self._placed()
        if placed and not rooms:
            raise RoborockException("the rooms are not known yet")
        pauses, in_cleaning = table_write_pauses(status), status.in_cleaning
        rows = self._rows(rooms) if placed else []
        table = not self._table_is(await raw.get_room_settings_raw(self._command), rows)
        motor = self._expected()
        if automatic and (table or not self._matches(motor)) and not self._may_write():
            self._dirty = False
            await self._async_save()
            return
        if table:
            await raw.set_room_settings_raw(self._command, rows)
        self._written = rows
        set_motor = not self._matches(motor)
        if set_motor:
            await self._command.send(RoborockCommand.SET_CLEAN_MOTOR_MODE, [motor])
        self._dirty = False
        self._seen_reported = None
        if table or set_motor:
            try:
                await status.refresh()
            except RoborockException as err:
                _LOGGER.debug("Status of %s not re-read: %s", self._name(), err)
        await self._async_save()
        self._coordinator.async_update_listeners()
        if table and pauses:
            await self._async_undo_pause(in_cleaning)

    def _may_write(self) -> bool:
        """Count an automatic write; give up when something keeps undoing them."""
        if self._gave_up:
            return False
        now = dt_util.utcnow()
        while self._auto_writes and now - self._auto_writes[0] > _AUTO_WINDOW:
            self._auto_writes.popleft()
        if len(self._auto_writes) < _AUTO_LIMIT:
            self._auto_writes.append(now)
            return True
        self._gave_up = True
        _LOGGER.warning(
            "Something else keeps changing the cleaning settings of %s; they are left "
            "alone until a setting is changed here or Home Assistant restarts",
            self._name(),
        )
        return False

    async def _async_status_until(
        self, done: Callable[[RoborockStateCode | None], bool], seconds: float
    ) -> bool:
        """Wait for a state, reading the status once more if no push announced it."""
        if done(self._status.state):
            return True
        reached = asyncio.Event()

        @callback
        def _check() -> None:
            if done(self._status.state):
                reached.set()

        remove = self._status.add_update_listener(_check)
        try:
            async with asyncio.timeout(seconds):
                await reached.wait()
        except TimeoutError:
            try:
                await self._status.refresh()
            except RoborockException as err:
                _LOGGER.debug("Status of %s not re-read: %s", self._name(), err)
        finally:
            remove()
        return done(self._status.state)

    async def _async_undo_pause(self, in_cleaning: Any) -> None:
        """A table write pauses a cleaning robot: tell it to carry on."""
        command = resume_command(in_cleaning)

        def _paused(state: RoborockStateCode | None) -> bool:
            return state == RoborockStateCode.paused

        if command is None or not await self._async_status_until(_paused, _PAUSE_WITHIN):
            return
        if int(self._status.error_code or 0):
            return
        for _attempt in range(2):
            try:
                await self._command.send(command)
            except RoborockException as err:
                _LOGGER.debug("Resuming %s failed: %s", self._name(), err)
            if await self._async_status_until(lambda state: not _paused(state), _RESUME_WITHIN):
                return
        _LOGGER.warning(
            "%s stayed paused after its room settings changed; press start to carry on",
            self._name(),
        )

    # --- changes made by the user ---------------------------------------------

    async def _async_change(self, apply: Callable[[], None]) -> None:
        """Apply a change to the plan and write it (soon, if a clean is active).

        Raises RoborockException when an immediate write fails; the plan is then
        left as it was.
        """
        self._gave_up = False
        self._auto_writes.clear()
        if run_active(self._status):
            apply()
            self._dirty = True
            await self._async_save()
            self._later("write", _WRITE_DEBOUNCE, self._async_flush)
            return
        async with self._lock:
            self._cancel("write")
            before = self.house, copy.deepcopy(self._entries)
            apply()
            try:
                await self._async_write()
            except RoborockException:
                self.house, self._entries = before
                await self._async_save()
                raise

    async def _async_flush(self) -> None:
        async with self._lock:
            try:
                await self._async_write()
            except RoborockException as err:
                _LOGGER.warning(
                    "Could not send the new room settings to %s, "
                    "they are sent when the clean is over: %s",
                    self._name(),
                    err,
                )

    def _check(self, values: dict[str, Any], *, house: bool) -> None:
        """Reject values the robot does not have."""
        options = self.options()
        for key, value in values.items():
            allowed = options[key]
            if house and key in ("fan_speed", "water"):
                off = self._mappings()[key].get(self._off_codes()[key])
                allowed = [name for name in allowed if name != off]
            if value not in allowed:
                raise ServiceValidationError(
                    f"{self._name()} has no {key} {value!r}; choose one of {', '.join(map(str, allowed))}"
                )

    def _entry(
        self, segment: int, values: dict[str, Any], rooms: dict[int, str]
    ) -> dict[str, Any] | None:
        """One room's exceptions, checked; None when nothing is set."""
        if not rooms:
            raise ServiceValidationError(f"{self._name()} has not reported its rooms yet")
        if segment not in rooms:
            raise ServiceValidationError(f"{self._name()} has no room {segment}")
        set_values = {key: value for key, value in values.items() if value is not None}
        self._check(set_values, house=False)
        if set_values.get("repeat") == 1:
            del set_values["repeat"]
        if not set_values:
            return None
        if CleaningMode.CUSTOM not in self._supported_modes():
            raise ServiceValidationError(f"{self._name()} has no per-room settings")
        return {"segment": segment, "name": rooms[segment], **set_values}

    async def async_set_house(self, changes: dict[str, str]) -> None:
        """Change some house settings."""
        await self._async_learn()
        self._check(changes, house=True)
        await self._async_change(lambda: setattr(self, "house", {**self.house, **changes}))

    async def async_set_room(self, segment: int, values: dict[str, Any]) -> None:
        """Replace one room's exceptions; no values clears them."""
        await self._async_learn()
        entry = self._entry(segment, values, self._current_rooms())

        def _apply() -> None:
            self._entries = [e for e in self._entries if e["segment"] != segment]
            if entry is not None:
                self._entries.append(entry)

        await self._async_change(_apply)

    async def async_set_rooms(self, rooms: list[dict[str, Any]]) -> None:
        """Replace every room's exceptions."""
        await self._async_learn()
        current = self._current_rooms()
        by_segment = {room["segment"]: room for room in rooms}
        entries = [
            entry
            for segment, room in by_segment.items()
            if (
                entry := self._entry(
                    segment, {k: v for k, v in room.items() if k != "segment"}, current
                )
            )
        ]

        def _apply() -> None:
            self._entries = entries

        await self._async_change(_apply)
