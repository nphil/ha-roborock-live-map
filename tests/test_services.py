"""The integration's services: validation, what they send and what they answer."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pytest_homeassistant.common import MockConfigEntry
import voluptuous as vol
from roborock.data import RoborockStateCode as State
from roborock.exceptions import RoborockException, RoborockInvalidStatus
from roborock.roborock_typing import RoborockCommand as Cmd

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.roborock_live_map import services
from custom_components.roborock_live_map.const import DOMAIN

VACUUM = "vacuum.robo"


@pytest.fixture
async def rig(hass, make_rig):
    rig = await make_rig()
    entry = MockConfigEntry(domain="roborock")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("roborock", "duid1")}
    )
    er.async_get(hass).async_get_or_create(
        "vacuum", "roborock", "duid1", suggested_object_id="robo", device_id=device.id
    )
    await rig.plan.async_sync()
    await rig.settle()
    hass.data[DOMAIN] = {
        "test": [
            SimpleNamespace(
                coordinator=rig.coordinator,
                device=device,
                dock_device=None,
                name=rig.name,
                fast_map=rig.watcher,
                settings=rig.settings,
                pending=rig.pending,
                plan=rig.plan,
            )
        ]
    }
    remove = services.async_setup_services(hass)
    yield rig
    remove()


async def _call(hass, service, data=None, response=False):
    return await hass.services.async_call(
        DOMAIN,
        service,
        {"entity_id": VACUUM, **(data or {})},
        blocking=True,
        return_response=response,
    )


@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("set_house_settings", {}),
        ("set_room", {"segment": 16, "repeat": 4}),
        ("clean_rooms", {"segments": []}),
        ("clean_zones", {"zones": [[0, 0, 1, 1]] * 6}),
        ("clean_zones", {"zones": [[0, 0, 1]]}),
        ("go_to", {"x": 1}),
        ("save_limits", {"no_go": [[0] * 8] * 18, "walls": [], "no_mop": []}),
        ("save_limits", {"no_go": [], "walls": []}),
    ],
)
async def test_invalid_calls_reach_nothing(hass, rig, service, data):
    with pytest.raises(vol.Invalid):
        await _call(hass, service, data)
    assert rig.robot.names() == []


@pytest.mark.parametrize(
    ("in_cleaning", "command", "result"),
    [
        (3, Cmd.RESUME_SEGMENT_CLEAN, "resumed"),
        (2, Cmd.RESUME_ZONED_CLEAN, "resumed"),
        (1, Cmd.APP_START, "resumed"),
        (0, Cmd.APP_START, "started"),
    ],
)
async def test_start_resumes_or_starts_whatever_in_returning_says(
    hass, rig, in_cleaning, command, result
):
    # in_returning is stale: core's start would send the robot home instead.
    rig.robot.set(state=State.paused, in_cleaning=in_cleaning, in_returning=1)
    assert await _call(hass, "start", response=True) == {"result": result}
    assert rig.robot.names() == [command]


@pytest.mark.parametrize(
    ("service", "data", "sent"),
    [
        (
            "clean_rooms",
            {"segments": [16, 17], "repeat": 2},
            (Cmd.APP_SEGMENT_CLEAN, [{"segments": [16, 17], "repeat": 2}]),
        ),
        (
            "clean_zones",
            {"zones": [[20000.4, 21000, 22000, 23000]]},
            (Cmd.APP_ZONED_CLEAN, [[20000, 21000, 22000, 23000, 1]]),
        ),
        ("go_to", {"x": 25500.6, "y": 25400}, (Cmd.APP_GOTO_TARGET, [25501, 25400])),
    ],
)
async def test_cleaning_commands_and_the_status_read_after(hass, rig, service, data, sent):
    reads = rig.robot.reads
    await _call(hass, service, data)
    assert rig.robot.sent == [sent]
    assert rig.robot.reads == reads + 1


async def test_save_limits_replaces_every_limit_and_rereads_the_map(hass, rig):
    maps = rig.coordinator.home_refreshes
    no_go, wall, no_mop = [1, 2, 3, 4, 5, 6, 7, 8], [9, 10, 11, 12], [8, 7, 6, 5, 4, 3, 2, 1]
    await _call(hass, "save_limits", {"no_go": [no_go], "walls": [wall], "no_mop": [no_mop]})
    assert rig.robot.sent == [(Cmd.SAVE_MAP, [[0, *no_go], [1, *wall], [2, *no_mop]])]
    assert rig.coordinator.home_refreshes == maps + 1


async def test_room_services(hass, rig):
    await _call(hass, "set_house_settings", {"mode": "vacuum"})
    await _call(hass, "set_room", {"segment": 16, "fan_speed": "max", "water": None})
    await _call(hass, "set_room_settings", {"rooms": [{"segment": 17, "repeat": 2}]})
    assert rig.plan.house["mode"] == "vacuum"
    assert rig.plan.rooms() == {"17": {"name": "Hall", "repeat": 2}}


async def test_set_room_order_says_whether_it_is_set_or_waiting(hass, rig):
    assert await _call(hass, "set_room_order", {"rooms": [17]}, response=True) == {
        "result": "applied"
    }
    rig.robot.set(in_cleaning=1)
    assert await _call(hass, "set_room_order", {"rooms": [16]}, response=True) == {
        "result": "pending"
    }


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            RoborockInvalidStatus({"code": -10007, "message": "invalid status"}),
            "Robo can't do that while cleaning.",
        ),
        (
            RoborockException("Command timed out after 10s"),
            "Robo didn't answer. Nothing was changed as far as we know; try again in a moment.",
        ),
        (RoborockException({"code": -1, "message": "no such room"}), "Robo refused: no such room"),
    ],
)
async def test_errors_say_what_happened(hass, rig, error, message):
    if isinstance(error, RoborockException) and "timed out" in str(error):
        error.__cause__ = TimeoutError()
    rig.robot.failures = [error]
    with pytest.raises(HomeAssistantError) as raised:
        await _call(hass, "clean_rooms", {"segments": [16]})
    assert str(raised.value) == message
    assert raised.value.__cause__ is error
