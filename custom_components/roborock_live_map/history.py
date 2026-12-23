"""Clean-history store: record list, selection, and historical maps.

The record list comes from the core coordinator's CleanSummaryTrait (core
already refreshes get_clean_summary every poll; only the LAST record's detail
is fetched by core). Details for every other record are fetched here with
get_clean_record and cached forever -- a finished record never changes.

Historical maps are saved here when a clean ends (see snapshots), because the
self-hosted local_roborock_server does not answer get_clean_record_map (it
times out at the library's 10 s deadline on every channel, while get_map_v1 on
the same channel returns in ~1 s). A clean is matched to its record by the time
it ended. A record without a saved map is still asked from the robot; map_error
carries the reason when that fails.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
import logging
from pathlib import Path
from typing import Any

from homeassistant.components.roborock.coordinator import RoborockDataUpdateCoordinator
from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from roborock.roborock_typing import RoborockCommand

from .const import DOMAIN, HISTORY_STALE
from .entity import apply_room_names, current_map_content
from .fast_map import FastMapRefresher
from .helpers import Listeners, Tasks
from .map_payload import serialize
from .snapshots import SnapshotFiles

_LOGGER = logging.getLogger(__name__)

MAX_RECORDS = 20

_SHORTEST_RUN = 60  # seconds; shorter cleans are not worth a map
_END_TOLERANCE = 600  # seconds between a record's end and the end we saw
_RECORD_WAIT = 60  # seconds between looks for the record of a finished clean
_GIVE_UP = timedelta(minutes=30)


def _format_duration(seconds: int | None) -> str | None:
    if not seconds:
        return None
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60}h {minutes % 60:02d}m"


@dataclass
class _Finished:
    """The map of a clean that ended, waiting for its record."""

    started: datetime
    ended: datetime
    payload: dict[str, Any]
    image: bytes | None


class CleanHistory:
    """Clean records, their saved maps and the selected map, for one vacuum."""

    def __init__(
        self, hass, coordinator: RoborockDataUpdateCoordinator, watcher: FastMapRefresher
    ) -> None:
        """Initialize an empty history store."""
        self._hass = hass
        self._coordinator = coordinator
        self._watcher = watcher
        self._listeners = Listeners()
        self._tasks = Tasks(hass)
        self._details: dict[int, dict[str, Any]] = {}
        self._fetch_lock = asyncio.Lock()
        self._save_lock = asyncio.Lock()
        self._last_refresh: datetime | None = None
        self._files = SnapshotFiles(
            Path(hass.config.path(".storage", f"{DOMAIN}_history", coordinator.duid_slug))
        )
        self._mapped: set[int] = set()
        self._finished: list[_Finished] = []
        self._cancel_retry: CALLBACK_TYPE | None = None

        self.records: list[dict[str, Any]] = []
        self.selected: int | None = None
        #: The rendered map of the selected record.
        self.image: bytes | None = None
        #: The selected record's map as fetched from the robot, when not saved.
        self.map_content: Any | None = None
        self.map_error: str | None = None
        self.loaded = False

    # --- lifecycle and listeners ----------------------------------------------

    async def async_load(self) -> None:
        """Find out which records have a saved map."""
        self._mapped = await self._async_read(self._files.begins) or set()

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Save the map of every clean that ends; returns the function that stops it."""
        unsubscribe = self._watcher.run_finished.add(self._on_run_finished)

        @callback
        def _stop() -> None:
            unsubscribe()
            if self._cancel_retry is not None:
                self._cancel_retry()
            self._tasks.cancel()

        return _stop

    def add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Subscribe to store updates; returns the unsubscribe callback."""
        return self._listeners.add(listener)

    async def _async_read(self, read: Callable[..., Any], *args: Any) -> Any | None:
        """Read saved files off the loop; None when they cannot be read."""
        try:
            return await self._hass.async_add_executor_job(read, *args)
        except Exception as err:  # noqa: BLE001 - history is never worth an error
            _LOGGER.debug("Saved clean map unreadable: %s", err)
            return None

    # --- saving finished cleans -------------------------------------------------

    @callback
    def _on_run_finished(self, started: datetime) -> None:
        self._tasks.spawn(self._async_capture(started, dt_util.utcnow()), "history_capture")

    async def _async_capture(self, started: datetime, ended: datetime) -> None:
        """Take the final map now; its record follows a little later."""
        try:
            await self._watcher.async_refresh()
            content = current_map_content(self._coordinator)
            if content is None or content.map_data is None:
                return
            apply_room_names(self._coordinator, content.map_data)
            payload = await self._hass.async_add_executor_job(
                partial(
                    serialize,
                    content.map_data,
                    content.raw_api_response,
                    self._coordinator.properties_api.status,
                )
            )
        except Exception as err:  # noqa: BLE001 - history is never worth an error
            _LOGGER.debug("Final map of the clean not taken: %s", err)
            return
        self._finished.append(_Finished(started, ended, payload, content.image_content))
        await self._async_save_finished()

    def _record_of(self, finished: _Finished) -> dict[str, Any] | None:
        """The record that ended closest to when this clean was seen to end."""
        ended = finished.ended.timestamp()
        near = [
            record
            for record in self.records
            if record["end"] is not None
            and record["end"] >= finished.started.timestamp() - 60
            and abs(record["end"] - ended) <= _END_TOLERANCE
            and record["begin"] not in self._mapped
        ]
        return min(near, key=lambda record: abs(record["end"] - ended), default=None)

    async def _async_save_finished(self) -> None:
        """Save each waiting map under its record, or look again in a while."""
        async with self._save_lock:
            # The newest detail may have been read before its clean was over.
            if self._details:
                del self._details[max(self._details)]
            try:
                await self.async_refresh(force=True)
            except Exception as err:  # noqa: BLE001 - tried again below
                _LOGGER.debug("Clean records not read: %s", err)
            for finished in list(self._finished):
                record = self._record_of(finished)
                if record is None:
                    if dt_util.utcnow() - finished.ended > _GIVE_UP:
                        self._finished.remove(finished)
                    continue
                self._finished.remove(finished)
                begin = record["begin"]
                duration = record["duration"]
                if duration is None:
                    duration = record["end"] - begin
                if duration < _SHORTEST_RUN:
                    continue
                try:
                    await self._hass.async_add_executor_job(
                        self._files.save, begin, finished.payload, finished.image
                    )
                except Exception as err:  # noqa: BLE001 - a full disk must not break anything
                    _LOGGER.debug("Map of the clean %s not saved: %s", begin, err)
                    continue
                await self.async_load()
                self.records = [
                    {**r, "has_map": r["begin"] in self._mapped} for r in self.records
                ]
                self._listeners.notify()
        if self._finished and self._cancel_retry is None:
            self._cancel_retry = async_call_later(self._hass, _RECORD_WAIT, self._on_retry)

    @callback
    def _on_retry(self, _now: datetime) -> None:
        self._cancel_retry = None
        self._tasks.spawn(self._async_save_finished(), "history_save")

    # --- records -------------------------------------------------------------

    @property
    def stale(self) -> bool:
        """True when the record list should be refetched."""
        return (
            self._last_refresh is None
            or dt_util.utcnow() - self._last_refresh > HISTORY_STALE
        )

    async def async_refresh(self, force: bool = False) -> None:
        """Refresh the record list, fetching details for new records only."""
        if not force and not self.stale:
            return
        if self._fetch_lock.locked():
            return
        async with self._fetch_lock:
            trait = self._coordinator.properties_api.clean_summary
            begins = sorted({int(b) for b in (trait.records or [])}, reverse=True)[
                :MAX_RECORDS
            ]
            for begin in begins:
                if begin in self._details:
                    continue
                try:
                    record = await trait.get_clean_record(begin)
                except Exception as err:  # noqa: BLE001 - keep the list usable
                    _LOGGER.debug("get_clean_record %s failed: %s", begin, err)
                    continue
                self._details[begin] = {
                    "begin": record.begin,
                    "end": record.end,
                    "duration": record.duration,
                    "area_m2": record.square_meter_area,
                    "complete": bool(record.complete) if record.complete is not None else None,
                }
            self._last_refresh = dt_util.utcnow()
            self._rebuild_records(begins)
            self.loaded = True
            self._listeners.notify()

    def _rebuild_records(self, begins: list[int]) -> None:
        """Assemble the public record list with unique human labels."""
        records: list[dict[str, Any]] = []
        seen: dict[str, int] = {}
        for begin in begins:
            detail = self._details.get(begin)
            if detail is None:
                continue
            started = dt_util.as_local(datetime.fromtimestamp(begin, tz=dt_util.UTC))
            parts = [started.strftime("%a %d %b, %H:%M")]
            if (duration := _format_duration(detail.get("duration"))) is not None:
                parts.append(duration)
            if detail.get("area_m2") is not None:
                parts.append(f"{detail['area_m2']} m²")
            label = " · ".join(parts)
            if (count := seen.get(label)) is not None:
                seen[label] = count + 1
                label = f"{label} ({count + 1})"
            else:
                seen[label] = 1
            records.append({**detail, "label": label, "has_map": begin in self._mapped})
        self.records = records

    def record_for_begin(self, begin: int) -> dict[str, Any] | None:
        """The public record dict for one begin timestamp."""
        return next((r for r in self.records if r["begin"] == begin), None)

    def begin_for_label(self, label: str) -> int | None:
        """The begin timestamp behind one of the current option labels."""
        return next((r["begin"] for r in self.records if r["label"] == label), None)

    # --- selection + historical map -------------------------------------------

    async def async_select(self, begin: int | None) -> None:
        """Select a record (None clears) and load its map."""
        self.selected = begin
        self.image = None
        self.map_content = None
        self.map_error = None
        if begin is not None and begin in self._mapped:
            self.image = await self._async_read(self._files.image, begin)
        if begin is not None and self.image is None:
            try:
                self.map_content = await self._fetch_record_map(begin)
                self.image = self.map_content.image_content
            except Exception as err:  # noqa: BLE001 - surfaced via map_error
                self.map_error = f"{type(err).__name__}: {err}"
                _LOGGER.debug(
                    "get_clean_record_map %s failed for %s: %s",
                    begin,
                    self._coordinator.duid_slug,
                    err,
                )
        self._listeners.notify()

    async def _fetch_record_map(self, begin: int) -> Any:
        """Fetch and parse one historical record map.

        Uses the dedicated map RPC channel (the one GET_MAP_V1 rides), because
        the generic command channel cannot carry map blobs.
        """
        map_trait = self._coordinator.properties_api.map_content
        raw = await map_trait.rpc_channel.send_command(
            RoborockCommand.GET_CLEAN_RECORD_MAP, params=[begin]
        )
        if not isinstance(raw, bytes):
            raise ValueError(f"Unexpected get_clean_record_map response: {type(raw)}")
        return await self._hass.async_add_executor_job(
            map_trait.converter.parse_map_content, raw
        )

    async def async_map_payload(self, begin: int, include_grid: bool = True) -> dict[str, Any]:
        """The live-map-shaped JSON payload for one historical record."""
        payload = None
        if begin in self._mapped:
            payload = await self._async_read(self._files.payload, begin, include_grid)
        if payload is None:
            if self.selected == begin and self.map_content is not None:
                content = self.map_content
            else:
                content = await self._fetch_record_map(begin)
            map_data = content.map_data
            if map_data is None:
                raise ValueError("Record map did not parse")
            apply_room_names(self._coordinator, map_data)
            payload = await self._hass.async_add_executor_job(
                partial(
                    serialize,
                    map_data,
                    content.raw_api_response,
                    None,
                    include_grid=include_grid,
                )
            )
        payload["record"] = self.record_for_begin(begin) or {"begin": begin}
        return payload
