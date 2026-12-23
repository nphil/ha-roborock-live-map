"""Maps of finished cleans, saved on disk. Everything here blocks.

One directory per vacuum: `<begin>.json.gz` (the live map payload without its
grid), `<begin>.png` (the rendered map) and `grid-<hash>.json.gz`, shared by
the runs that have the same grid. `<begin>` is the clean record's start time.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

from homeassistant.util.file import write_utf8_file_atomic

KEPT_RUNS = 30

_SUFFIX = ".json.gz"


def _write(path: Path, data: bytes) -> None:
    write_utf8_file_atomic(str(path), data, mode="wb")


def _pack(value: Any) -> bytes:
    return gzip.compress(json.dumps(value, separators=(",", ":")).encode())


def _unpack(path: Path) -> Any:
    return json.loads(gzip.decompress(path.read_bytes()))


class SnapshotFiles:
    """The saved runs of one vacuum, the newest KEPT_RUNS of them."""

    def __init__(self, directory: Path) -> None:
        """Initialize; the directory is made on the first save."""
        self._directory = directory

    def _grid(self, grid_hash: str) -> Path:
        return self._directory / f"grid-{grid_hash}{_SUFFIX}"

    def begins(self) -> set[int]:
        """The records that have a saved map."""
        names = (path.name.removesuffix(_SUFFIX) for path in self._directory.glob(f"*{_SUFFIX}"))
        return {int(name) for name in names if name.isdigit()}

    def save(self, begin: int, payload: dict[str, Any], image: bytes | None) -> None:
        """Save one run and drop the ones beyond KEPT_RUNS."""
        self._directory.mkdir(parents=True, exist_ok=True)
        meta = dict(payload)
        grid = meta.pop("grid", None)
        if grid is not None and not (path := self._grid(grid["hash"])).exists():
            _write(path, _pack(grid))
        if image is not None:
            _write(self._directory / f"{begin}.png", image)
        # Last, so a run that is listed is complete.
        _write(self._directory / f"{begin}{_SUFFIX}", _pack(meta))
        self._prune()

    def payload(self, begin: int, include_grid: bool) -> dict[str, Any]:
        """The saved map payload, shaped like the live one."""
        meta = _unpack(self._directory / f"{begin}{_SUFFIX}")
        if not include_grid:
            meta.pop("carpet", None)
            return meta
        grid_hash = meta.get("grid_hash")
        meta["grid"] = _unpack(self._grid(grid_hash)) if grid_hash else None
        return meta

    def image(self, begin: int) -> bytes:
        """The saved rendered map."""
        return (self._directory / f"{begin}.png").read_bytes()

    def _prune(self) -> None:
        begins = sorted(self.begins(), reverse=True)
        for old in begins[KEPT_RUNS:]:
            for name in (f"{old}{_SUFFIX}", f"{old}.png"):
                (self._directory / name).unlink(missing_ok=True)
        used = {
            self._grid(grid_hash)
            for begin in begins[:KEPT_RUNS]
            if (grid_hash := _unpack(self._directory / f"{begin}{_SUFFIX}").get("grid_hash"))
        }
        for path in self._directory.glob(f"grid-*{_SUFFIX}"):
            if path not in used:
                path.unlink()
