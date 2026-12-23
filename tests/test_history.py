"""Maps of finished cleans are saved, matched to their record and served."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from roborock.data import RoborockStateCode as State
from test_payload import parse

from homeassistant.util import dt as dt_util

from custom_components.roborock_live_map.history import CleanHistory
from custom_components.roborock_live_map.snapshots import SnapshotFiles

PNG = b"rendered map"


class Summary:
    """The core clean summary trait: record ids and their details."""

    def __init__(self) -> None:
        self.details: dict[int, SimpleNamespace] = {}

    @property
    def records(self):
        return list(self.details)

    def add(self, begin, end):
        self.details[begin] = SimpleNamespace(
            begin=begin, end=end, duration=end - begin, square_meter_area=9.5, complete=1
        )

    async def get_clean_record(self, begin):
        return self.details[begin]


@pytest.fixture
async def setup(hass, make_rig, tmp_path):
    hass.config.config_dir = str(tmp_path)
    rig = await make_rig()
    map_data, raw = parse({2})
    rig.coordinator.home.home_map_content[0] = SimpleNamespace(
        map_data=map_data, raw_api_response=raw, image_content=PNG
    )
    summary = Summary()
    rig.coordinator.properties_api.clean_summary = summary
    history = CleanHistory(hass, rig.coordinator, rig.watcher)
    await history.async_load()
    stop = history.async_start()
    yield SimpleNamespace(rig=rig, history=history, summary=summary, hass=hass)
    stop()


async def _run(setup, seconds, record=True):
    """A clean of this long; returns its begin time."""
    rig = setup.rig
    await rig.state(State.cleaning, in_cleaning=1)
    begin = int(dt_util.utcnow().timestamp())
    rig.freezer.tick(seconds)
    if record:
        setup.summary.add(begin, begin + seconds)
    await rig.state(State.charging, in_cleaning=0)
    await setup.hass.async_block_till_done(wait_background_tasks=True)
    return begin


async def test_the_map_of_a_finished_clean_is_saved_and_served(hass, setup):
    begin = await _run(setup, 300)
    history = setup.history
    assert [(r["begin"], r["has_map"]) for r in history.records] == [(begin, True)]

    payload = await history.async_map_payload(begin)
    assert payload["record"]["begin"] == begin
    assert payload["grid"]["width"] == 7 and payload["carpet"]
    small = await history.async_map_payload(begin, include_grid=False)
    assert "grid" not in small and "carpet" not in small
    await history.async_select(begin)
    assert history.image == PNG and history.map_error is None

    after_restart = CleanHistory(hass, setup.rig.coordinator, setup.rig.watcher)
    await after_restart.async_load()
    await after_restart.async_refresh(force=True)
    assert after_restart.records[0]["has_map"]


async def test_the_record_may_appear_later(setup):
    rig = setup.rig
    begin = await _run(setup, 300, record=False)
    setup.summary.add(begin, begin + 300)
    await rig.advance(61)
    await setup.hass.async_block_till_done(wait_background_tasks=True)
    assert setup.history.records[0]["has_map"]


async def test_a_very_short_clean_is_not_kept(setup):
    await _run(setup, 40)
    assert [r["has_map"] for r in setup.history.records] == [False]


async def test_an_unreadable_saved_map_falls_back_to_the_robot(hass, setup, tmp_path):
    begin = await _run(setup, 300)
    saved = tmp_path / ".storage" / "roborock_live_map_history" / "duid1" / f"{begin}.json.gz"
    saved.write_bytes(b"not gzip")
    map_data, raw = parse(set())

    async def _from_robot(_begin):
        return SimpleNamespace(map_data=map_data, raw_api_response=raw, image_content=PNG)

    setup.history._fetch_record_map = _from_robot  # noqa: SLF001 - the robot side
    payload = await setup.history.async_map_payload(begin)
    assert payload["run"] is None and payload["carpet"] is None


def test_only_the_newest_thirty_runs_and_their_grids_are_kept(tmp_path):
    files = SnapshotFiles(tmp_path / "runs")
    for begin in range(1, 33):
        grid = {"hash": "old" if begin <= 2 else "new", "cells": ""}
        files.save(begin, {"grid": grid, "grid_hash": grid["hash"]}, b"png")
    assert files.begins() == set(range(3, 33))
    assert files.payload(32, include_grid=True)["grid"]["hash"] == "new"
    names = {path.name for path in (tmp_path / "runs").iterdir()}
    assert "grid-old.json.gz" not in names and "1.png" not in names
