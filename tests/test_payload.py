"""The map payload: carpet bitmap, hashes and run state."""

from __future__ import annotations

import base64
import gzip
import struct

from fake_robot import FakeRobot
from roborock.data import RoborockStateCode as State
from roborock.map.map_parser import MapParser, MapParserConfig

from custom_components.roborock_live_map.map_payload import serialize

WIDTH, HEIGHT = 7, 3


def map_blob(carpet: set[int]) -> bytes:
    """A map with one IMAGE block and, for carpet, one SUBMAP block."""
    header = bytearray(20)
    header[:2] = b"rr"
    struct.pack_into("<H", header, 2, len(header))
    cells = WIDTH * HEIGHT
    image = struct.pack("<HHI4i", 2, 24, cells, 100, 200, HEIGHT, WIDTH) + b"\xff" * cells
    blob = bytes(header) + image
    if carpet:
        blob += struct.pack("<HHI", 17, 8, cells) + bytes(i in carpet for i in range(cells))
    return blob


def parse(carpet: set[int]):
    blob = map_blob(carpet)
    return MapParser(MapParserConfig()).parse(blob).map_data, gzip.compress(blob)


async def _status():
    robot = FakeRobot()
    robot.set(
        state=State.washing_the_mop,
        in_cleaning=3,
        clean_percent=40,
        clean_area=12_500_000,
        clean_time=600,
    )
    await robot.status.refresh()
    return robot.status


async def test_carpet_bitmap_matches_the_grid_cells():
    carpet = {1, 7, 8, 20}
    map_data, raw = parse(carpet)
    payload = serialize(map_data, raw, await _status())
    grid = payload["grid"]
    assert (grid["width"], grid["height"]) == (WIDTH, HEIGHT)
    packed = base64.b64decode(payload["carpet"])
    assert len(packed) == (WIDTH * HEIGHT + 7) // 8
    cells = range(WIDTH * HEIGHT)
    assert {i for i in cells if packed[i >> 3] >> (i & 7) & 1} == carpet
    assert payload["grid_hash"] == grid["hash"]


async def test_without_the_grid_the_hashes_and_run_are_still_there():
    map_data, raw = parse({3})
    full = serialize(map_data, raw, await _status())
    small = serialize(map_data, raw, await _status(), include_grid=False)
    assert "grid" not in small and "carpet" not in small
    assert (small["grid_hash"], small["carpet_hash"]) == (full["grid_hash"], full["carpet_hash"])
    assert small["carpet_hash"]
    assert small["run"] == {
        "active": True,
        "unfinished": True,
        "state": "washing_the_mop",
        "clean_percent": 40,
        "clean_area_m2": 12.5,
        "clean_time_s": 600,
    }


def test_no_carpet():
    map_data, raw = parse(set())
    payload = serialize(map_data, raw, None)
    assert payload["carpet"] is None and payload["carpet_hash"] is None
    assert payload["run"] is None
    assert payload["no_carpet_areas"] is None
