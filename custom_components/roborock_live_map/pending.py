"""Settings the robot will not take while it cleans, kept until it does.

The carpet-when-mopping mode and the room cleaning order are refused with
"invalid status" during a clean (also when it is paused), and a write is lost
when the robot does not answer. Such a choice is kept, across restarts, and
written when the robot changes state, when the run ends, at startup and every
minute. The latest choice per setting wins.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any

from roborock.exceptions import RoborockException, RoborockInvalidStatus

from homeassistant.components.roborock.coordinator import RoborockDataUpdateCoordinator
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from . import raw_commands as raw
from .entity import is_unreachable
from .fast_map import FastMapRefresher
from .helpers import Listeners, Tasks, VacuumStore
from .settings import RawSettings

_LOGGER = logging.getLogger(__name__)

CARPET_CLEAN_MODE = "carpet_clean_mode"
ROOM_ORDER = "room_order"

_RETRY_EVERY = timedelta(seconds=60)


@dataclass(frozen=True)
class _Setting:
    label: str
    read: Callable[..., Awaitable[Any]]
    write: Callable[..., Awaitable[None]]
    record: Callable[[RawSettings, Any], None]


_SETTINGS = {
    CARPET_CLEAN_MODE: _Setting(
        "carpet setting",
        raw.get_carpet_clean_mode,
        raw.set_carpet_clean_mode,
        RawSettings.apply_carpet_clean_mode,
    ),
    ROOM_ORDER: _Setting(
        "room order", raw.get_room_order, raw.set_room_order, RawSettings.apply_room_order
    ),
}


def _should_wait(err: RoborockException) -> bool:
    return isinstance(err, RoborockInvalidStatus) or is_unreachable(err)


class PendingSettings:
    """Carpet mode and room order for one vacuum, applied now or later."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: RoborockDataUpdateCoordinator,
        settings: RawSettings,
        store: VacuumStore,
        watcher: FastMapRefresher,
        name: Callable[[], str],
    ) -> None:
        """Initialize; what is waiting comes from the store."""
        self._hass = hass
        self._coordinator = coordinator
        self._settings = settings
        self._store = store
        self._watcher = watcher
        self._name = name
        self._tasks = Tasks(hass)
        self._listeners = Listeners()
        self._lock = asyncio.Lock()
        self._retry_task: asyncio.Task[None] | None = None
        self._retry_again = False
        self._seen_state: Any = None

    @property
    def _command(self):
        return self._coordinator.properties_api.command

    @property
    def _waiting(self) -> dict[str, Any]:
        return self._store.data.setdefault("pending", {})

    def waiting(self, key: str) -> Any | None:
        """The value still to be written for a setting, or None."""
        return self._waiting.get(key)

    def add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Be told when something starts or stops waiting."""
        return self._listeners.add(listener)

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Start retrying; returns the function that stops it."""
        unsubscribe = [
            self._watcher.status_listeners.add(self._on_status),
            self._watcher.run_finished.add(self._retry_soon),
            async_track_time_interval(self._hass, self._retry_soon, _RETRY_EVERY),
        ]
        self._seen_state = self._coordinator.properties_api.status.state
        self._retry_soon()

        @callback
        def _stop() -> None:
            for remove in unsubscribe:
                remove()
            self._tasks.cancel()

        return _stop

    async def submit(self, key: str, value: Any) -> str:
        """Write a setting; "applied", or "pending" if the robot cannot take it now.

        Any other refusal raises RoborockException.
        """
        setting = _SETTINGS[key]
        async with self._lock:
            if await self._async_read(setting) == value:
                await self._async_forget(key)
                setting.record(self._settings, value)
                return "applied"
            try:
                await self._async_write(setting, value)
            except RoborockException as err:
                if not _should_wait(err):
                    raise
                _LOGGER.debug("%s of %s waits: %s", setting.label, self._name(), err)
                self._waiting[key] = value
                await self._async_changed()
                return "pending"
            await self._async_forget(key)
            actual = await self._async_read(setting)
            setting.record(self._settings, value if actual is None else actual)
        if actual is not None and actual != value:
            raise HomeAssistantError(f"{self._name()} did not keep the new {setting.label}.")
        return "applied"

    async def _async_read(self, setting: _Setting) -> Any | None:
        try:
            return await setting.read(self._command)
        except Exception as err:  # noqa: BLE001 - unknown is not the same
            _LOGGER.debug("Could not read the %s of %s: %s", setting.label, self._name(), err)
            return None

    async def _async_write(self, setting: _Setting, value: Any) -> None:
        try:
            await setting.write(self._command, value)
        except RoborockInvalidStatus:
            raise
        except RoborockException:
            await setting.write(self._command, value)

    async def _async_changed(self) -> None:
        await self._store.async_save()
        self._listeners.notify()

    async def _async_forget(self, key: str) -> None:
        if self._waiting.pop(key, None) is not None:
            await self._async_changed()

    @callback
    def _on_status(self) -> None:
        state = self._coordinator.properties_api.status.state
        if state != self._seen_state:
            self._seen_state = state
            self._retry_soon()

    @callback
    def _retry_soon(self, _trigger: datetime | None = None) -> None:
        if not self._waiting:
            return
        if self._retry_task is not None and not self._retry_task.done():
            self._retry_again = True
            return
        self._retry_task = self._tasks.spawn(self._async_retry(), "pending")

    async def _async_retry(self) -> None:
        self._retry_again = True
        while self._retry_again:
            self._retry_again = False
            async with self._lock:
                for key in list(self._waiting):
                    await self._async_retry_one(key)

    async def _async_retry_one(self, key: str) -> None:
        setting, value = _SETTINGS[key], self._waiting[key]
        actual = await self._async_read(setting)
        if actual != value:
            try:
                await self._async_write(setting, value)
            except RoborockException as err:
                if _should_wait(err):
                    _LOGGER.debug("%s of %s still waits: %s", setting.label, self._name(), err)
                    return
                _LOGGER.warning(
                    "Giving up on the new %s for %s: %s", setting.label, self._name(), err
                )
                await self._async_forget(key)
                return
            actual = await self._async_read(setting)
            if actual is not None and actual != value:
                _LOGGER.warning("%s did not keep the new %s", self._name(), setting.label)
        setting.record(self._settings, value if actual is None else actual)
        await self._async_forget(key)
