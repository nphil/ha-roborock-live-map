"""Settings the robot refuses while cleaning wait until it takes them."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from roborock.data import RoborockStateCode as State
from roborock.exceptions import RoborockException
from roborock.mqtt.session import MqttSessionException
from roborock.roborock_typing import RoborockCommand as Cmd

from homeassistant.exceptions import HomeAssistantError

from custom_components.roborock_live_map.pending import CARPET_CLEAN_MODE, ROOM_ORDER
from custom_components.roborock_live_map.select import CarpetModeSelect
from custom_components.roborock_live_map.sensor import RoomOrderSensor


async def _busy(make_rig):
    rig = await make_rig()
    await rig.state(State.cleaning, in_cleaning=1)
    return rig


async def _finish(rig):
    await rig.state(State.charging, in_cleaning=0)


async def test_refused_setting_is_applied_once_the_robot_changes_state(make_rig):
    rig = await _busy(make_rig)
    assert await rig.pending.submit(ROOM_ORDER, [17, 16]) == "pending"
    assert rig.pending.waiting(ROOM_ORDER) == [17, 16]
    assert rig.robot.order == []
    await _finish(rig)
    assert rig.robot.order == [17, 16]
    assert rig.pending.waiting(ROOM_ORDER) is None
    assert rig.settings.room_order == [17, 16]


async def test_the_latest_choice_wins(make_rig):
    rig = await _busy(make_rig)
    assert await rig.pending.submit(CARPET_CLEAN_MODE, 2) == "pending"
    assert await rig.pending.submit(CARPET_CLEAN_MODE, 1) == "pending"
    await _finish(rig)
    assert rig.robot.carpet_mode == 1
    assert rig.robot.names().count(Cmd.SET_CARPET_CLEAN_MODE) == 1


async def test_choosing_the_current_value_cancels_a_waiting_one(make_rig):
    rig = await _busy(make_rig)
    assert await rig.pending.submit(CARPET_CLEAN_MODE, 2) == "pending"
    assert await rig.pending.submit(CARPET_CLEAN_MODE, 0) == "applied"
    assert rig.pending.waiting(CARPET_CLEAN_MODE) is None
    await _finish(rig)
    assert rig.robot.names() == []


async def test_waiting_settings_survive_a_restart(make_rig):
    rig = await _busy(make_rig)
    assert await rig.pending.submit(ROOM_ORDER, [17]) == "pending"
    rig.stop()

    restarted = await make_rig(rig.robot)
    assert restarted.pending.waiting(ROOM_ORDER) == [17]
    # Nothing announces that the robot is free again: the minute retry finds out.
    rig.robot.set(state=State.charging, in_cleaning=0)
    await restarted.advance(61)
    assert rig.robot.order == [17]
    assert restarted.pending.waiting(ROOM_ORDER) is None


async def test_no_connection_keeps_the_choice_waiting(make_rig):
    rig = await make_rig()
    rig.robot.down = MqttSessionException("Could not publish message, MQTT client not connected")
    assert await rig.pending.submit(ROOM_ORDER, [17]) == "pending"
    await rig.advance(61)
    assert rig.pending.waiting(ROOM_ORDER) == [17]
    rig.robot.down = None
    await rig.advance(61)
    assert rig.robot.order == [17]


async def test_other_errors_are_retried_once_then_raised(make_rig):
    rig = await make_rig()
    error = RoborockException({"code": -10005, "message": "bad params"})
    rig.robot.failures = [error]
    assert await rig.pending.submit(ROOM_ORDER, [17]) == "applied"
    rig.robot.failures = [error, error]
    with pytest.raises(RoborockException):
        await rig.pending.submit(ROOM_ORDER, [16])
    assert rig.pending.waiting(ROOM_ORDER) is None


async def test_a_value_the_robot_does_not_keep_is_an_error(make_rig):
    rig = await make_rig()
    rig.robot.keeps_order = False
    with pytest.raises(HomeAssistantError, match="Robo did not keep the new room order"):
        await rig.pending.submit(ROOM_ORDER, [17])


async def test_select_shows_the_real_value_and_what_waits(hass, make_rig):
    rig = await _busy(make_rig)
    rig.settings.carpet_clean_mode = 0
    runtime = SimpleNamespace(
        coordinator=rig.coordinator, device=None, settings=rig.settings, pending=rig.pending
    )
    select = CarpetModeSelect(runtime)
    select.hass = hass
    await select.async_select_option("ignore")  # must not raise while cleaning
    assert select.current_option == "avoid"
    assert select.extra_state_attributes == {"pending": "ignore"}
    await _finish(rig)
    assert select.current_option == "ignore"
    assert select.extra_state_attributes == {}


async def test_room_order_sensor_shows_the_waiting_order(make_rig):
    rig = await _busy(make_rig)
    runtime = SimpleNamespace(
        coordinator=rig.coordinator, device=None, settings=rig.settings, pending=rig.pending
    )
    sensor = RoomOrderSensor(runtime)
    assert "pending_order" not in sensor.extra_state_attributes
    await rig.pending.submit(ROOM_ORDER, [17, 16])
    attributes = sensor.extra_state_attributes
    assert attributes["pending_order"] == [17, 16]
    assert attributes["pending_names"] == ["Hall", "Kitchen"]
