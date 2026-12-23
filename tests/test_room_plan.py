"""The room plan: house settings, exceptions per room, and keeping the robot on them."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fake_robot import row
from roborock.data import RoborockStateCode as State
from roborock.exceptions import RoborockException
from roborock.roborock_typing import RoborockCommand as Cmd

from homeassistant.exceptions import ServiceValidationError

from custom_components.roborock_live_map.sensor import RoomSettingsSensor

HOUSE = {"mode": "vac_and_mop", "fan_speed": "turbo", "water": "intense", "route": "standard"}
CUSTOM = (106, 204, 302)
TURBO_INTENSE = (103, 203, 300)


async def _plan(make_rig, table=()):
    """A started rig whose plan has been learned from the robot."""
    rig = await make_rig()
    rig.robot.table = [dict(entry) for entry in table]
    await rig.plan.async_sync()
    await rig.settle()
    return rig


async def _clean(rig, in_cleaning=3, state=State.segment_cleaning):
    await rig.state(state, in_cleaning=in_cleaning)


async def _done(rig):
    await rig.state(State.charging, in_cleaning=0)


def _writes(rig):
    return [name for name in rig.robot.names() if name != Cmd.APP_START]


# --- first start --------------------------------------------------------------------


async def test_first_start_takes_the_house_and_exceptions_from_the_robot(make_rig):
    rig = await _plan(make_rig, [row(16, 104, 203, 303), row(17, 103, 203, 300)])
    assert rig.plan.house == HOUSE
    assert rig.plan.rooms() == {
        "16": {"name": "Kitchen", "fan_speed": "max", "route": "deep_plus"}
    }
    assert rig.robot.rows == [(16, 104, 203, 303, 1), (17, 103, 203, 300, 1)]
    assert rig.robot.motor == CUSTOM
    assert rig.plan.active


async def test_first_start_in_custom_mode_uses_the_vacuum_and_mop_presets(make_rig):
    rig = await make_rig()
    rig.robot.set(fan_power=106, water_box_mode=204, mop_mode=302)
    await rig.plan.async_sync()
    await rig.settle()
    assert rig.plan.house == {
        "mode": "vac_and_mop",
        "fan_speed": "balanced",
        "water": "standard",
        "route": "standard",
    }
    # Custom with no exception means nothing: the house settings are put back.
    assert rig.robot.motor == (102, 202, 300)


async def test_the_plan_survives_a_restart(make_rig):
    rig = await _plan(make_rig, [row(16, 104, 203, 303), row(17, 103, 203, 300)])
    rig.stop()
    restarted = await make_rig(rig.robot)
    assert restarted.plan.house == HOUSE
    assert restarted.plan.rooms() == rig.plan.rooms()


# --- what the robot gets --------------------------------------------------------------


async def test_without_exceptions_the_house_codes_are_written_and_the_table_cleared(make_rig):
    rig = await _plan(make_rig, [row(16, 104, 203, 303), row(17, 103, 203, 300)])
    await rig.plan.async_set_room(16, {})
    assert rig.plan.rooms() == {}
    assert rig.robot.table == []
    assert rig.robot.motor == TURBO_INTENSE


async def test_suction_and_water_survive_a_vacuum_only_spell(make_rig):
    rig = await _plan(make_rig)
    await rig.plan.async_set_house({"mode": "vacuum"})
    assert rig.robot.motor == (103, 200, 300)
    assert rig.plan.house["water"] == "intense"
    await rig.plan.async_set_house({"mode": "vac_and_mop"})
    assert rig.robot.motor == TURBO_INTENSE


async def test_every_room_gets_a_row_and_the_mode_is_house_wide(make_rig):
    rig = await _plan(make_rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max", "water": "mild"})
    assert rig.robot.rows == [(16, 104, 201, 300, 1), (17, 103, 203, 300, 1)]
    await rig.plan.async_set_house({"mode": "vacuum"})
    assert rig.robot.rows == [(16, 104, 200, 300, 1), (17, 103, 200, 300, 1)]
    await rig.plan.async_set_house({"mode": "mop"})
    assert rig.robot.rows == [(16, 105, 201, 300, 1), (17, 105, 203, 300, 1)]


async def test_a_room_can_be_vacuumed_only_but_never_left_out(make_rig):
    rig = await _plan(make_rig)
    await rig.plan.async_set_room(16, {"water": "off"})
    assert rig.robot.rows[0] == (16, 103, 200, 300, 1)
    await rig.plan.async_set_room(16, {"water": "off", "fan_speed": "off"})
    assert rig.robot.rows[0] == (16, 103, 203, 300, 1)


async def test_set_rooms_replaces_every_exception(make_rig):
    rig = await _plan(make_rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    await rig.plan.async_set_rooms([{"segment": 17, "route": "deep", "water": None}])
    assert rig.plan.rooms() == {"17": {"name": "Hall", "route": "deep"}}


async def test_unchanged_settings_are_not_written_but_repeat_is(make_rig):
    rig = await _plan(make_rig)
    await rig.plan.async_set_room(16, {"repeat": 2})
    sent = len(rig.robot.sent)
    await rig.plan.async_set_room(16, {"repeat": 2})
    assert len(rig.robot.sent) == sent
    await rig.plan.async_set_room(16, {"repeat": 3})  # the robot never echoes repeat
    assert rig.robot.rows[0] == (16, 103, 203, 300, 3)


@pytest.mark.parametrize(
    "change",
    [
        lambda plan: plan.async_set_room(99, {"fan_speed": "max"}),
        lambda plan: plan.async_set_room(16, {"water": "gushing"}),
        lambda plan: plan.async_set_house({"fan_speed": "off"}),
        lambda plan: plan.async_set_house({"mode": "custom"}),
    ],
)
async def test_values_the_robot_does_not_have_are_rejected(make_rig, change):
    rig = await _plan(make_rig)
    with pytest.raises(ServiceValidationError):
        await change(rig.plan)
    assert rig.robot.names() == []


async def test_a_failed_write_leaves_the_plan_as_it_was(make_rig):
    rig = await _plan(make_rig)
    rig.robot.down = RoborockException("Command timed out after 10s")
    with pytest.raises(RoborockException):
        await rig.plan.async_set_room(16, {"fan_speed": "max"})
    assert rig.plan.rooms() == {}


async def test_room_settings_sensor(make_rig):
    rig = await _plan(make_rig, [row(16, 104, 203, 303), row(17, 103, 203, 300)])
    sensor = RoomSettingsSensor(
        SimpleNamespace(coordinator=rig.coordinator, device=None, plan=rig.plan)
    )
    assert sensor.available
    assert sensor.native_value == 1
    assert sensor.extra_state_attributes == {
        "house": HOUSE,
        "rooms": {"16": {"name": "Kitchen", "fan_speed": "max", "route": "deep_plus"}},
        "active": True,
        "options": {
            "mode": ["vacuum", "vac_and_mop", "mop"],
            "fan_speed": ["quiet", "balanced", "turbo", "max", "off"],
            "water": ["off", "mild", "standard", "intense"],
            "route": ["standard", "deep", "deep_plus"],
            "repeat": [1, 2, 3],
        },
    }


# --- changes made elsewhere -----------------------------------------------------------


async def test_a_change_made_while_idle_becomes_the_house_setting(make_rig):
    rig = await _plan(make_rig)
    rig.robot.set(fan_power=104)
    await rig.poll()
    await rig.advance(8)
    assert rig.plan.house["fan_speed"] == "turbo"
    await rig.advance(3)
    assert rig.plan.house["fan_speed"] == "max"
    assert rig.robot.names() == []


async def test_water_turned_off_elsewhere_means_vacuum_only(make_rig):
    rig = await _plan(make_rig)
    rig.robot.set(water_box_mode=200)
    await rig.poll()
    await rig.advance(11)
    assert rig.plan.house == {**HOUSE, "mode": "vacuum"}


async def test_suction_turned_off_elsewhere_means_mop_only(make_rig):
    rig = await _plan(make_rig)
    rig.robot.set(fan_power=105)
    await rig.poll()
    await rig.advance(11)
    assert rig.plan.house == {**HOUSE, "mode": "mop"}


async def test_exceptions_are_reapplied_on_a_new_house_setting(make_rig):
    rig = await _plan(make_rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    rig.robot.set(fan_power=102, water_box_mode=202, mop_mode=300)
    await rig.poll()
    await rig.advance(11)
    assert rig.plan.house == {**HOUSE, "fan_speed": "balanced", "water": "standard"}
    assert rig.robot.rows == [(16, 104, 202, 300, 1), (17, 102, 202, 300, 1)]
    assert rig.robot.motor == CUSTOM


async def test_a_change_during_a_clean_lasts_until_it_is_over(make_rig):
    rig = await _plan(make_rig)
    await _clean(rig)
    rig.robot.set(fan_power=104)
    await rig.poll()
    await rig.advance(11)
    assert rig.robot.motor[0] == 104
    assert rig.plan.house == HOUSE
    await _done(rig)
    await rig.advance(6)
    assert rig.robot.motor == TURBO_INTENSE
    assert rig.plan.house == HOUSE


async def test_it_gives_up_instead_of_fighting(make_rig, caplog):
    rig = await _plan(make_rig)
    for _ in range(5):
        rig.robot.set(fan_power=106, water_box_mode=204, mop_mode=302)
        await rig.poll()
        await rig.advance(11)
        assert rig.robot.motor == TURBO_INTENSE
    for _ in range(2):
        rig.robot.set(fan_power=106, water_box_mode=204, mop_mode=302)
        await rig.poll()
        await rig.advance(11)
        assert rig.robot.motor == CUSTOM
        rig.robot.set(fan_power=103, water_box_mode=203, mop_mode=300)
        await rig.poll()
    assert caplog.text.count("Something else keeps changing") == 1
    await rig.plan.async_set_house({"fan_speed": "max"})
    assert rig.robot.motor == (104, 203, 300)


# --- a schedule's own settings ------------------------------------------------------


async def test_temporary_settings_are_left_alone_until_that_run_ends(make_rig):
    rig = await _plan(make_rig)
    rig.plan.temporary()
    rig.robot.set(fan_power=104)
    await rig.poll()
    await rig.advance(11)
    assert rig.plan.house == HOUSE  # not taken for the user's own choice
    await _clean(rig, in_cleaning=1, state=State.cleaning)
    await rig.advance(130)
    assert rig.robot.motor[0] == 104
    await _done(rig)
    await rig.advance(6)
    assert rig.robot.motor == TURBO_INTENSE


async def test_temporary_settings_end_when_no_run_starts(make_rig):
    rig = await _plan(make_rig)
    rig.plan.temporary()
    rig.robot.set(fan_power=104)
    await rig.poll()
    await rig.advance(100)
    assert rig.robot.motor[0] == 104
    await rig.advance(21)
    assert rig.robot.motor == TURBO_INTENSE
    assert rig.plan.house == HOUSE


# --- renumbered rooms ---------------------------------------------------------------


async def test_exceptions_follow_the_room_name(make_rig):
    rig = await _plan(make_rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    rig.robot.rooms = {20: "Kitchen", 16: "Hall"}
    await rig.poll()
    assert rig.plan.rooms() == {"20": {"name": "Kitchen", "fan_speed": "max"}}
    assert rig.robot.rows == [(16, 103, 203, 300, 1), (20, 104, 203, 300, 1)]


async def test_a_room_that_is_gone_is_reported_and_not_applied(make_rig):
    rig = await _plan(make_rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    rig.robot.rooms = {17: "Hall", 18: "Study"}
    await rig.poll()
    assert rig.plan.rooms() == {}
    assert rig.plan.lost_rooms() == ["Kitchen"]
    sensor = RoomSettingsSensor(
        SimpleNamespace(coordinator=rig.coordinator, device=None, plan=rig.plan)
    )
    assert sensor.extra_state_attributes["lost_rooms"] == ["Kitchen"]
    assert rig.robot.table == []
    assert rig.robot.motor == TURBO_INTENSE


async def test_a_renamed_room_keeps_its_exceptions(make_rig):
    rig = await _plan(make_rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    rig.robot.rooms = {16: "Galley", 17: "Hall"}
    await rig.poll()
    assert rig.plan.rooms() == {"16": {"name": "Galley", "fan_speed": "max"}}


# --- changes made while cleaning ------------------------------------------------------


async def test_the_pause_caused_by_a_table_write_is_undone(make_rig):
    rig = await _plan(make_rig)
    await _clean(rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    assert Cmd.SET_CUSTOMIZE_CLEAN_MODE not in rig.robot.names()
    await rig.advance(2)
    assert rig.robot.names().count(Cmd.RESUME_SEGMENT_CLEAN) == 1
    assert rig.robot.values["state"] == State.segment_cleaning
    assert rig.robot.rows[0] == (16, 104, 203, 300, 1)


async def test_quick_changes_are_written_once(make_rig):
    rig = await _plan(make_rig)
    await _clean(rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    await rig.advance(0.5)
    await rig.plan.async_set_room(17, {"fan_speed": "quiet"})
    await rig.advance(0.5)
    await rig.plan.async_set_room(16, {"fan_speed": "max", "route": "deep"})
    await rig.advance(2)
    assert rig.robot.names().count(Cmd.SET_CUSTOMIZE_CLEAN_MODE) == 1
    assert rig.robot.rows == [(16, 104, 203, 301, 1), (17, 101, 203, 300, 1)]


async def test_a_clean_that_was_already_paused_stays_paused(make_rig):
    rig = await _plan(make_rig)
    await _clean(rig, state=State.paused)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    await rig.advance(20)
    assert rig.robot.values["state"] == State.paused
    assert Cmd.RESUME_SEGMENT_CLEAN not in rig.robot.names()


async def test_no_resume_when_the_write_did_not_pause(make_rig):
    rig = await _plan(make_rig)
    rig.robot.pauses_on_table_write = False
    await _clean(rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    await rig.advance(2)
    await rig.advance(9)
    assert Cmd.RESUME_SEGMENT_CLEAN not in rig.robot.names()


async def test_no_resume_over_an_error(make_rig):
    rig = await _plan(make_rig)
    rig.robot.error_on_table_write = 5
    await _clean(rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    await rig.advance(2)
    assert Cmd.RESUME_SEGMENT_CLEAN not in rig.robot.names()


async def test_a_resume_that_does_not_take_is_tried_twice_then_reported(make_rig, caplog):
    rig = await _plan(make_rig)
    rig.robot.ignores_resume = True
    await _clean(rig, in_cleaning=2, state=State.zoned_cleaning)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    await rig.advance(2)
    await rig.advance(6)
    await rig.advance(6)
    assert rig.robot.names().count(Cmd.RESUME_ZONED_CLEAN) == 2
    assert "Robo stayed paused after its room settings changed" in caplog.text


async def test_nothing_is_written_automatically_during_a_clean(make_rig):
    rig = await _plan(make_rig)
    await rig.plan.async_set_room(16, {"fan_speed": "max"})
    await _clean(rig)
    sent = len(rig.robot.sent)
    rig.robot.set(fan_power=102, water_box_mode=202, mop_mode=300)
    rig.robot.rooms = {20: "Kitchen", 17: "Hall"}
    await rig.poll()
    for _ in range(3):
        await rig.advance(61)
    assert _writes(rig) and len(rig.robot.sent) == sent
    await _done(rig)
    await rig.advance(6)
    assert rig.robot.rows == [(17, 103, 203, 300, 1), (20, 104, 203, 300, 1)]
    assert rig.robot.motor == CUSTOM
