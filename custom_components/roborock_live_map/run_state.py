"""What the vacuum is doing, read from its status. No Home Assistant here.

The status `state` alone does not say whether a clean is over: between rooms
the robot washes its mop, empties the bin or drives home and reports exactly
that. `in_cleaning` stays set until the whole clean is finished.
"""

from __future__ import annotations

from typing import Any

from roborock.data import RoborockStateCode
from roborock.roborock_typing import RoborockCommand

# On the way to the dock. A per-room table write does not pause the robot here.
_RETURNING = frozenset({RoborockStateCode.returning_home, RoborockStateCode.docking})

# States in which the robot is working on a clean. Paused, error, idle and
# charging are left out on purpose, and so is the mop drying after a clean.
ACTIVE_STATES = frozenset(
    {
        RoborockStateCode.starting,
        RoborockStateCode.cleaning,
        RoborockStateCode.spot_cleaning,
        RoborockStateCode.going_to_target,
        RoborockStateCode.zoned_cleaning,
        RoborockStateCode.segment_cleaning,
        RoborockStateCode.emptying_the_bin,
        RoborockStateCode.washing_the_mop,
        RoborockStateCode.washing_the_mop_2,
        RoborockStateCode.going_to_wash_the_mop,
        RoborockStateCode.attaching_the_mop,
        RoborockStateCode.detaching_the_mop,
        *(state for state in RoborockStateCode if 6300 < int(state) <= 6310),
    }
) | _RETURNING

# Somebody drives the robot by hand.
_STEERED = frozenset({RoborockStateCode.remote_control_active, RoborockStateCode.manual_mode})

# States in which the robot drives, whether a clean is open or not.
_DRIVING = frozenset({RoborockStateCode.going_to_target, RoborockStateCode.mapping}) | _RETURNING | _STEERED

# `in_cleaning` (1 whole home, 2 zones, 3 rooms) -> the command that resumes it.
_RESUME_COMMANDS = {
    1: RoborockCommand.APP_START,
    2: RoborockCommand.RESUME_ZONED_CLEAN,
    3: RoborockCommand.RESUME_SEGMENT_CLEAN,
}


def run_unfinished(status: Any) -> bool:
    """Whether a clean has been started and not completed, paused or not."""
    return int(status.in_cleaning or 0) > 0


def run_active(status: Any) -> bool:
    """Whether the robot is working on a clean right now."""
    return run_unfinished(status) and status.state in ACTIVE_STATES


def on_the_move(status: Any) -> bool:
    """Whether the robot's place on the map changes now: in a clean, sent somewhere, going home or steered."""
    return run_active(status) or status.state in _DRIVING


def steered(status: Any) -> bool:
    """Whether somebody drives the robot by hand, so nothing else should use the connection."""
    return status.state in _STEERED


def table_write_pauses(status: Any) -> bool:
    """Whether writing the per-room table now would pause the robot."""
    return run_active(status) and status.state not in _RETURNING


def resume_command(in_cleaning: Any) -> RoborockCommand | None:
    """The command that resumes this kind of clean; None when there is none."""
    return _RESUME_COMMANDS.get(int(in_cleaning or 0))
