"""Small pieces shared by the per-vacuum stores."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN


class Listeners:
    """Callbacks that are told when something changes."""

    def __init__(self) -> None:
        """Start empty."""
        self._callbacks: list[Callable[..., None]] = []

    @callback
    def add(self, listener: Callable[..., None]) -> CALLBACK_TYPE:
        """Register a callback; returns the function that removes it."""
        self._callbacks.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._callbacks:
                self._callbacks.remove(listener)

        return _remove

    @callback
    def notify(self, *args: Any) -> None:
        """Call every callback."""
        for listener in list(self._callbacks):
            listener(*args)


class Tasks:
    """Background tasks that are cancelled together when the owner stops."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Start empty."""
        self._hass = hass
        self._tasks: set[asyncio.Task[Any]] = set()

    @callback
    def spawn(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        """Run a coroutine in the background."""
        # Not eagerly: running inside the listener that spawns it, the coroutine
        # could re-enter that listener before the caller has recorded the task.
        task = self._hass.async_create_background_task(
            coro, f"{DOMAIN}_{name}", eager_start=False
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @callback
    def cancel(self) -> None:
        """Cancel everything still running."""
        for task in list(self._tasks):
            task.cancel()


class VacuumStore:
    """One .storage file per vacuum: the room plan and the settings still waiting."""

    def __init__(self, hass: HomeAssistant, slug: str) -> None:
        """Initialize the store."""
        self._store: Store[dict[str, Any]] = Store(
            hass, 1, f"{DOMAIN}.settings_{slug}", atomic_writes=True
        )
        self.data: dict[str, Any] = {}

    async def async_load(self) -> None:
        """Read the file, if there is one."""
        data = await self._store.async_load()
        self.data = data if isinstance(data, dict) else {}

    async def async_save(self) -> None:
        """Write the file."""
        await self._store.async_save(self.data)
