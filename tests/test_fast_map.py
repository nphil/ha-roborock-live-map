"""Status and map stay fresh while the robot is on the move, and the end of a run is noticed."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from roborock.data import RoborockStateCode as State

from custom_components.roborock_live_map.run_state import run_active, run_unfinished


async def _cleaning(make_rig):
    rig = await make_rig()
    await rig.state(State.cleaning, in_cleaning=1)
    return rig


async def test_status_is_read_though_the_core_poll_never_runs(make_rig):
    rig = await _cleaning(make_rig)
    reads, maps = rig.robot.reads, rig.coordinator.home_refreshes
    for _ in range(3):
        await rig.advance(5)
    assert rig.robot.reads - reads == 3
    assert rig.coordinator.home_refreshes - maps == 3


async def test_the_end_of_a_run_stops_the_fast_refresh(make_rig):
    rig = await _cleaning(make_rig)
    finished = []
    rig.watcher.run_finished.add(finished.append)
    # Over, but the robot does not announce it: only a status read can tell.
    rig.robot.set(state=State.charging, in_cleaning=0)
    full = rig.coordinator.full_refreshes
    await rig.advance(5)
    assert rig.coordinator.full_refreshes == full + 1
    assert len(finished) == 1
    reads, maps = rig.robot.reads, rig.coordinator.home_refreshes
    await rig.advance(5)
    await rig.advance(5)
    assert (rig.robot.reads, rig.coordinator.home_refreshes) == (reads, maps)


async def test_the_map_follows_a_drive_without_a_clean_until_he_stands_still(make_rig):
    rig = await make_rig()
    await rig.state(State.going_to_target)
    maps = rig.coordinator.home_refreshes
    await rig.advance(5)
    await rig.advance(5)
    assert rig.coordinator.home_refreshes - maps == 2
    # On the way home the clean is already over; the last map is the one from the dock.
    await rig.state(State.returning_home)
    maps = rig.coordinator.home_refreshes
    await rig.advance(5)
    assert rig.coordinator.home_refreshes - maps == 1
    await rig.state(State.charging)
    assert rig.coordinator.home_refreshes - maps == 2
    await rig.advance(5)
    await rig.advance(5)
    assert rig.coordinator.home_refreshes - maps == 2


async def test_steering_by_hand_keeps_the_connection_free(make_rig):
    rig = await make_rig()
    await rig.state(State.remote_control_active)
    reads, maps = rig.robot.reads, rig.coordinator.home_refreshes
    await rig.advance(5)
    await rig.advance(5)
    assert (rig.robot.reads, rig.coordinator.home_refreshes) == (reads, maps)
    await rig.state(State.idle)
    assert rig.coordinator.home_refreshes == maps + 1


async def test_full_refresh_at_most_once_a_minute_while_cleaning(make_rig):
    rig = await _cleaning(make_rig)
    full = rig.coordinator.full_refreshes
    for _ in range(11):
        await rig.advance(5)
    assert rig.coordinator.full_refreshes == full
    for _ in range(2):
        await rig.advance(5)
    assert rig.coordinator.full_refreshes == full + 1


async def test_a_state_change_reads_the_whole_status_once(make_rig):
    rig = await make_rig()
    reads = rig.robot.reads
    await rig.state(State.washing_the_mop, in_cleaning=3)
    assert rig.robot.reads == reads + 1
    # A push that changes something else does not.
    rig.robot.set(fan_power=104)
    rig.robot.push()
    await rig.settle()
    assert rig.robot.reads == reads + 1


@pytest.mark.parametrize(
    ("state", "in_cleaning", "active", "unfinished"),
    [
        (State.washing_the_mop, 3, True, True),
        (State.going_to_wash_the_mop, 1, True, True),
        (State.returning_home, 1, True, True),
        (State.paused, 3, False, True),
        (State.charging, 1, False, True),
        (State.idle, 2, False, True),
        (State.emptying_the_bin, 0, False, False),
        (State.charging, 0, False, False),
    ],
)
def test_run_state(state, in_cleaning, active, unfinished):
    status = SimpleNamespace(state=state, in_cleaning=in_cleaning)
    assert (run_active(status), run_unfinished(status)) == (active, unfinished)
