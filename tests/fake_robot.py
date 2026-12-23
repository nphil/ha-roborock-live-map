"""A stand-in robot behind python-roborock's real status trait.

Commands are answered and recorded here. ``StatusTrait`` is the library's own,
so status reads, pushes and listeners behave as in production; only the wire is
faked. Nothing here says how a physical robot behaves beyond what the tests set.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import timedelta
from types import SimpleNamespace

from pytest_homeassistant.common import async_fire_time_changed
from roborock.data import RoborockStateCode
from roborock.device_features import DeviceFeatures
from roborock.devices.traits.v1.status import StatusTrait
from roborock.exceptions import RoborockInvalidStatus
from roborock.roborock_message import RoborockDataProtocol
from roborock.roborock_typing import RoborockCommand as Cmd

from custom_components.roborock_live_map.fast_map import FastMapRefresher
from custom_components.roborock_live_map.helpers import VacuumStore
from custom_components.roborock_live_map.pending import PendingSettings
from custom_components.roborock_live_map.room_plan import RoomPlan
from custom_components.roborock_live_map.run_state import ACTIVE_STATES
from custom_components.roborock_live_map.settings import RawSettings

_FEATURES = (
    "is_support_water_mode",
    "is_mop_shake_module_supported",
    "is_pure_clean_mop_supported",
    "is_clean_route_setting_supported",
    "is_customized_clean_supported",
    "is_careful_slow_mop_supported",
)
_ECHOED = ("segment", "fan_power", "water_box_mode", "mop_mode")
_GETS = (
    Cmd.GET_STATUS,
    Cmd.GET_CUSTOMIZE_CLEAN_MODE,
    Cmd.GET_CARPET_CLEAN_MODE,
    Cmd.GET_CLEAN_SEQUENCE,
)
ROOMS = {16: "Kitchen", 17: "Hall"}


def features() -> DeviceFeatures:
    values = {field.name: False for field in dataclasses.fields(DeviceFeatures)}
    return DeviceFeatures(**{**values, **dict.fromkeys(_FEATURES, True)})


def row(segment: int, fan: int, water: int, route: int = 300) -> dict[str, int]:
    return {"segment": segment, "fan_power": fan, "water_box_mode": water, "mop_mode": route}


class FakeRobot:
    """The robot's state, and every command it accepted."""

    def __init__(self) -> None:
        self.values = {
            "state": int(RoborockStateCode.charging),
            "battery": 100,
            "fan_power": 103,
            "water_box_mode": 203,
            "mop_mode": 300,
            "in_cleaning": 0,
            "in_returning": 0,
            "error_code": 0,
            "clean_percent": 0,
            "clean_area": 0,
            "clean_time": 0,
        }
        self.rooms = dict(ROOMS)
        self.table: list[dict[str, int]] = []
        self.carpet_mode = 0
        self.order: list[int] = []
        self.sent: list[tuple] = []
        self.reads = 0
        #: Raised by every command while set (robot or connection gone).
        self.down: Exception | None = None
        #: Raised by the next writes, one each.
        self.failures: list[Exception] = []
        self.keeps_order = True
        self.pauses_on_table_write = True
        self.error_on_table_write = 0
        self.ignores_resume = False
        self.status = StatusTrait(features())
        self.status._rpc_channel = self  # noqa: SLF001 - the library's own seam

    def set(self, **values) -> None:
        """Change the robot without telling anyone (only a status read shows it)."""
        self.values.update({key: int(value) for key, value in values.items()})

    def push(self) -> None:
        """What the robot announces by itself."""
        self.status.update_from_dps(
            {
                RoborockDataProtocol.STATE: self.values["state"],
                RoborockDataProtocol.FAN_POWER: self.values["fan_power"],
                RoborockDataProtocol.WATER_BOX_MODE: self.values["water_box_mode"],
            }
        )

    @property
    def motor(self) -> tuple[int, int, int]:
        return (
            self.values["fan_power"],
            self.values["water_box_mode"],
            self.values["mop_mode"],
        )

    @property
    def rows(self) -> list[tuple]:
        """The room table as (segment, fan, water, route, repeat)."""
        return sorted(
            (*(entry[key] for key in _ECHOED), entry.get("repeat", 1)) for entry in self.table
        )

    def names(self) -> list:
        """The commands accepted so far."""
        return [command for command, _params in self.sent]

    async def send_command(self, command, params=None, **_kwargs):
        return await self.send(command, params)

    async def send(self, command, params=None):
        if self.down is not None:
            raise self.down
        if command == Cmd.GET_STATUS:
            self.reads += 1
            return [dict(self.values)]
        if command == Cmd.GET_CUSTOMIZE_CLEAN_MODE:
            return [{key: entry[key] for key in _ECHOED} for entry in self.table]
        if command == Cmd.GET_CARPET_CLEAN_MODE:
            return [{"carpet_clean_mode": self.carpet_mode}]
        if command == Cmd.GET_CLEAN_SEQUENCE:
            return list(self.order)
        if self.failures:
            raise self.failures.pop(0)
        busy = self.values["in_cleaning"]
        if busy and command in (Cmd.SET_CARPET_CLEAN_MODE, Cmd.SET_CLEAN_SEQUENCE):
            raise RoborockInvalidStatus({"code": -10007, "message": "invalid status"})
        assert command not in _GETS
        self.sent.append((command, params))
        if command == Cmd.SET_CUSTOMIZE_CLEAN_MODE:
            self.table = [dict(entry) for entry in params]
            self._table_written()
        elif command == Cmd.SET_CLEAN_MOTOR_MODE:
            self.values.update(params[0])
            self.push()
        elif command == Cmd.SET_CARPET_CLEAN_MODE:
            self.carpet_mode = params["carpet_clean_mode"]
        elif command == Cmd.SET_CLEAN_SEQUENCE:
            if self.keeps_order:
                self.order = list(params)
        elif command in (Cmd.APP_START, Cmd.RESUME_ZONED_CLEAN, Cmd.RESUME_SEGMENT_CLEAN):
            if not self.ignores_resume:
                self.set(state=RoborockStateCode.segment_cleaning)
                self.push()
        return ["ok"]

    def _table_written(self) -> None:
        state = RoborockStateCode(self.values["state"])
        working = state in ACTIVE_STATES and state != RoborockStateCode.returning_home
        if self.values["in_cleaning"] and working and self.pauses_on_table_write:
            self.set(state=RoborockStateCode.paused, error_code=self.error_on_table_write)
            self.push()


class FakeCoordinator:
    """The parts of the core coordinator this integration uses.

    It never polls on its own: while the map is refreshed every few seconds the
    core coordinator's poll timer is re-armed each time and never fires.
    """

    def __init__(self, robot: FakeRobot) -> None:
        self.duid_slug = "duid1"
        self.config_entry = SimpleNamespace(entry_id="roborock-entry")
        self.device_info = {"identifiers": {("roborock", "duid1")}}
        self.last_update_success = True
        self.last_home_update = None
        self.full_refreshes = 0
        self.home_refreshes = 0
        self._listeners: list = []
        self.home = SimpleNamespace(
            home_map_content={}, refresh=self._refresh_home, _rooms_trait=None
        )
        self.properties_api = SimpleNamespace(
            status=robot.status,
            command=robot,
            rooms=_Rooms(robot),
            home=self.home,
            maps=SimpleNamespace(current_map=0),
            clean_summary=None,
        )

    def async_add_listener(self, listener, context=None):
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def async_update_listeners(self) -> None:
        for listener in list(self._listeners):
            listener()

    async def async_refresh(self) -> None:
        self.full_refreshes += 1
        await self.properties_api.status.refresh()
        self.async_update_listeners()

    async def async_request_refresh(self) -> None:
        await self.async_refresh()

    async def _refresh_home(self) -> None:
        self.home_refreshes += 1


class _Rooms:
    def __init__(self, robot: FakeRobot) -> None:
        self._robot = robot

    @property
    def room_map(self) -> dict:
        return {segment: SimpleNamespace(name=name) for segment, name in self._robot.rooms.items()}

    async def refresh(self) -> None:
        return None


async def settle(hass) -> None:
    """Let everything that can run without time passing run."""
    for _ in range(50):
        await asyncio.sleep(0)
    await hass.async_block_till_done()


class Rig:
    """One vacuum's watcher, settings, pending writes and room plan, started."""

    def __init__(self, hass, freezer, robot: FakeRobot) -> None:
        self.hass = hass
        self.freezer = freezer
        self.robot = robot
        self.coordinator = FakeCoordinator(robot)
        self.store = VacuumStore(hass, "duid1")
        self.watcher = FastMapRefresher(hass, self.coordinator)
        self.settings = RawSettings(hass, self.coordinator)
        self.pending = PendingSettings(
            hass, self.coordinator, self.settings, self.store, self.watcher, self.name
        )
        self.plan: RoomPlan | None = None
        self._stops: list = []

    @staticmethod
    def name() -> str:
        return "Robo"

    async def start(self) -> None:
        await self.store.async_load()
        self.plan = RoomPlan(self.hass, self.coordinator, self.store, self.watcher, self.name)
        self._stops = [
            self.watcher.async_start(),
            self.pending.async_start(),
            self.plan.async_start(),
        ]
        await settle(self.hass)

    def stop(self) -> None:
        for stop in self._stops:
            stop()
        self._stops = []

    async def settle(self) -> None:
        await settle(self.hass)

    async def advance(self, seconds: float) -> None:
        self.freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(self.hass)
        await settle(self.hass)

    async def poll(self) -> None:
        """A status read followed by the coordinator telling its listeners."""
        await self.robot.status.refresh()
        self.coordinator.async_update_listeners()
        await settle(self.hass)

    async def state(self, state, **values) -> None:
        """The robot changes what it is doing and says so."""
        self.robot.set(state=state, **values)
        self.robot.push()
        await settle(self.hass)
