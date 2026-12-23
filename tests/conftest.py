"""Test harness.

The package is registered without running its __init__ (which needs the whole
integration set up); everything else is imported for real, including
python-roborock and the core Roborock integration's modules.

Run (needs pytest-homeassistant and requirements-test.txt):

    pytest tests
"""

from __future__ import annotations

from pathlib import Path
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parent.parent
PKG = "custom_components.roborock_live_map"


def _package(name: str, path: Path) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    sys.modules[name] = module
    return module


def _register_package() -> None:
    if PKG in sys.modules:
        return
    ccs = _package("custom_components", ROOT / "custom_components")
    ccs.roborock_live_map = _package(PKG, ROOT / "custom_components" / "roborock_live_map")


_register_package()


@pytest.fixture
async def make_rig(hass, freezer):
    """Build started rigs (see fake_robot); all are stopped at teardown."""
    from fake_robot import FakeRobot, Rig, settle

    freezer.move_to("2026-10-28 12:00:00+00:00")
    rigs = []

    async def _make(robot: FakeRobot | None = None) -> Rig:
        rig = Rig(hass, freezer, robot or FakeRobot())
        rigs.append(rig)
        await rig.start()
        return rig

    yield _make
    for rig in rigs:
        rig.stop()
    await settle(hass)
