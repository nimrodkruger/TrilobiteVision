"""Adapter from the shared native recording reader to frame references.

All pixel access in the pipeline goes through `FrameSource.read`, which reads
by seek in native sensor orientation. Nothing here parses the disk format
itself; `trilobite.recording.reader` is the single interpretation.
"""

from __future__ import annotations

from collections import OrderedDict
from pathlib import Path

import numpy as np

from ..recording.reader import ChunkCheck, read_frame


def _ns(x: float | int | None, scale: float) -> int | None:
    if x is None:
        return None
    return int(round(float(x) * scale))


def t_mono_ns(record: dict) -> int | None:
    return _ns(record.get("t_mono"), 1e9)


def t_wall_ns(record: dict) -> int | None:
    return _ns(record.get("t_wall"), 1e9)


def sensor_ts_ns(record: dict) -> int | None:
    v = record.get("sensor_timestamp")
    return None if v is None else int(v)


class FrameSource:
    """Reads admitted frames by (chunk path, row), with a small LRU cache."""

    def __init__(self, cache_frames: int = 8):
        self._checks: dict[str, ChunkCheck] = {}
        self._cache: OrderedDict[tuple[str, int], np.ndarray] = OrderedDict()
        self._cap = cache_frames

    def register(self, check: ChunkCheck) -> None:
        self._checks[str(Path(check.npy).resolve())] = check

    def read(self, chunk_path: str | Path, row: int) -> np.ndarray:
        key = (str(Path(chunk_path).resolve()), int(row))
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        check = self._checks.get(key[0])
        arr = read_frame(Path(chunk_path), int(row), check)
        self._cache[key] = arr
        if len(self._cache) > self._cap:
            self._cache.popitem(last=False)
        return arr

    def read_float(self, chunk_path: str | Path, row: int) -> np.ndarray:
        return self.read(chunk_path, row).astype(np.float32)
