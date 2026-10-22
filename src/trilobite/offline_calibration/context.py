"""The state every stage receives: dataset, run directory, readers, progress."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .artifacts import Progress, read_json, sqlite_db
from .config import Dataset
from .ingest import FrameSource


@dataclass
class RunContext:
    dataset: Dataset
    run_dir: Path
    progress: Progress
    source: FrameSource = field(default_factory=FrameSource)
    batch: bool = False
    notes: list[str] = field(default_factory=list)
    _frame_cache: dict = field(default_factory=dict, repr=False)

    @property
    def cfg(self):
        return self.dataset.m.analysis

    def path(self, *parts: str) -> Path:
        return Path(self.run_dir).joinpath(*parts)

    def json(self, *parts: str) -> Any:
        return read_json(self.path(*parts))

    def frames(
        self,
        session_id: str | None = None,
        camera_id: str | None = None,
        admitted_only: bool = True,
    ) -> list[dict[str, Any]]:
        """Frame references from inventory.sqlite, in stored order."""
        q = "SELECT * FROM frames WHERE 1=1"
        args: list[Any] = []
        if session_id:
            q += " AND session_id=?"
            args.append(session_id)
        if camera_id:
            q += " AND camera_id=?"
            args.append(camera_id)
        if admitted_only:
            q += " AND admitted=1"
        q += " ORDER BY session_id, camera_id, seq"
        with sqlite_db(self.path("inventory.sqlite")) as con:
            con.row_factory = _dict_factory
            rows = con.execute(q, args).fetchall()
        for r in rows:
            self.source_register(r)
        return rows

    def source_register(self, r: dict[str, Any]) -> None:
        pass

    def frame(self, session_id: str, camera_id: str, seq: int) -> dict[str, Any]:
        key = (session_id, camera_id)
        if key not in self._frame_cache:
            self._frame_cache[key] = {f["seq"]: f for f in self.frames(session_id, camera_id)}
        return self._frame_cache[key][int(seq)]

    def read(self, frame: dict[str, Any]):
        return self.source.read_float(frame["chunk_path"], frame["row"])


def _dict_factory(cursor, row):
    return {d[0]: row[i] for i, d in enumerate(cursor.description)}
