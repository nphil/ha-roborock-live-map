"""Keep status and map fresh while the vacuum is on the move, and say when a run ends.

The core coordinator polls about every 15 s while cleaning and re-fetches the
map at most every 30 s (a cloud rate-limit precaution that the local stack does
not need). Refreshing the map notifies through the home trait, which re-arms the
coordinator's poll timer, so with a 5 s map refresh that poll would never run.
We therefore read the status ourselves on each tick and ask for a full
coordinator refresh once a minute, and read everything once more when it stands still.

The robot pushes only part of its status (state, but not `in_cleaning`), so a
pushed state change is followed by one full status read.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging

from roborock.data import RoborockStateCode

from homeassistant.components.roborock.coordinator import RoborockDataUpdateCoordinator
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import FAST_MAP_INTERVAL
from .helpers import Listeners, Tasks
from .run_state import on_the_move, run_unfinished, steered

_LOGGER = logging.getLogger(__name__)

_FULL_REFRESH_EVERY = timedelta(seconds=60)


class FastMapRefresher:
    """Watches one vacuum: fresh status and map while it is on the move, and run ends."""

    def __init__(self, hass: HomeAssistant, coordinator: RoborockDataUpdateCoordinator) -> None:
        """Initialize the watcher."""
        self._hass = hass
        self._coordinator = coordinator
        self._tasks = Tasks(hass)
        self._running = False
        self._tick_task: asyncio.Task[None] | None = None
        self._follow_task: asyncio.Task[None] | None = None
        self._follow_again = False
        self._seen_state: RoborockStateCode | None = None
        self._was_moving = False
        self._run_started: datetime | None = None
        self._last_full: datetime | None = None
        #: Called after every status update the integration sees.
        self.status_listeners = Listeners()
        #: Called with the time a run was first seen, once it is over.
        self.run_finished = Listeners()

    @property
    def _status(self):
        return self._coordinator.properties_api.status

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Start watching; returns the function that stops it."""
        self._seen_state = self._status.state
        unsubscribe = [
            async_track_time_interval(self._hass, self._on_tick, FAST_MAP_INTERVAL),
            self._status.add_update_listener(self._on_push),
            self._coordinator.async_add_listener(self._observe),
        ]
        self._observe()

        @callback
        def _stop() -> None:
            for remove in unsubscribe:
                remove()
            self._tasks.cancel()

        return _stop

    @callback
    def _observe(self) -> None:
        status = self._status
        moving = on_the_move(status)
        if moving and not self._was_moving:
            self._last_full = dt_util.utcnow()
        elif self._was_moving and not moving:
            self._tasks.spawn(self._async_stopped(), "stopped")
        self._was_moving = moving
        if run_unfinished(status):
            if self._run_started is None:
                self._run_started = dt_util.utcnow()
        elif self._run_started is not None:
            started, self._run_started = self._run_started, None
            self.run_finished.notify(started)
        self.status_listeners.notify()

    @callback
    def _on_push(self) -> None:
        """The robot pushed part of its status (or we just read all of it)."""
        state = self._status.state
        if state != self._seen_state:
            self._seen_state = state
            if self._follow_task is not None and not self._follow_task.done():
                self._follow_again = True
            else:
                self._follow_task = self._tasks.spawn(self._async_follow(), "state_change")
        self._observe()

    async def _async_follow(self) -> None:
        """Read the whole status after a state change, once more if it moved again."""
        self._follow_again = True
        while self._follow_again:
            self._follow_again = False
            await self.async_refresh_status()

    async def _async_stopped(self) -> None:
        """The robot stands still: read everything once more, then the map with its final place."""
        await self._coordinator.async_refresh()
        await self._async_refresh_quietly()

    async def async_refresh_status(self) -> bool:
        """Read the status now and tell the core entities; False if it failed."""
        try:
            await self._status.refresh()
        except Exception as err:  # noqa: BLE001 - the next tick or poll reads it again
            _LOGGER.debug("Status refresh failed for %s: %s", self._coordinator.duid_slug, err)
            return False
        self._coordinator.async_update_listeners()
        return True

    @callback
    def _on_tick(self, _now: datetime) -> None:
        # Skip rather than queue: a slow fetch must not stack up behind itself.
        busy = self._tick_task is not None and not self._tick_task.done()
        if not busy and on_the_move(self._status) and not steered(self._status):
            self._tick_task = self._tasks.spawn(self._async_tick(), "tick")

    async def _async_tick(self) -> None:
        if not await self.async_refresh_status() or not on_the_move(self._status):
            return
        await self._async_refresh_quietly()
        now = dt_util.utcnow()
        if self._last_full is not None and now - self._last_full >= _FULL_REFRESH_EVERY:
            self._last_full = now
            await self._coordinator.async_refresh()

    async def _async_refresh_quietly(self) -> None:
        try:
            await self.async_refresh()
        except Exception as err:  # noqa: BLE001 - a missed map is harmless; the next one is on its way
            _LOGGER.debug("Fast map refresh failed for %s: %s", self._coordinator.duid_slug, err)

    async def async_refresh(self) -> None:
        """Re-fetch the map now (also used after map edits, whatever the robot is doing)."""
        home = self._coordinator.properties_api.home
        if home is None or self._running:
            return
        self._running = True
        try:
            await home.refresh()
            self._coordinator.last_home_update = dt_util.utcnow()
        finally:
            self._running = False
