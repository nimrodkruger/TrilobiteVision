"""What a recording says about itself, and how to tell when it stopped being true.

This module holds the parts of recording provenance that are not about moving
frames to disk: the effective-control summary, the per-head reconciliation that
makes leading and trailing drops visible, the markers that stop a directory
from being silent about why it is empty, and the integrity manifest and
verifier that find a file damaged *after* the recorder had finished with it.

The pilot of 22 October 2026 (docs/recording-metadata-issues.md) is the
motivating case for every function here:

  * a recording directory with no journal and no explanation;
  * a chunk whose size was verified at close and was short by the time it was
    read back;
  * a journal that said no frame was unaccounted while the files said three
    per head were -- the frames dropped before the first and after the last
    stored frame, which no *interior* gap interval can name.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..storage.ledger import LEDGER_NAME, append_ledger, sha256_of  # noqa: F401
from ..storage.writer import verify_size, write_durably
from .buffer import FrameMeta

log = logging.getLogger(__name__)

# Written at arm time, before any chunk exists, so a directory the recorder
# created can never be wholly mute. Superseded (not deleted) by recording.json.
INTENT_NAME = "recording.intent.json"
# Written when a directory is abandoned: arm failed, start failed, the process
# was told to release. Says why.
ABORT_NAME = "recording.aborted.json"
# Sizes of every file the recorder produced, written last.
INTEGRITY_NAME = "integrity.json"
# Optional content hashes, written by `trilobite-verify --write-checksums`.
CHECKSUM_NAME = "SHA256SUMS"

INTEGRITY_SCHEMA = 1

# Names as the still sidecars use them (`acquisition.controls.effective`), so a
# video frame and a still can be compared without a translation table.
CONTROL_KEYS = ("ExposureTime", "AnalogueGain", "DigitalGain")


# -- effective controls ---------------------------------------------------


class ControlTracker:
    """Summarises the EFFECTIVE controls a head's frames reported.

    Fed one `FrameMeta` per frame on the capture side, so it has to be cheap:
    a handful of comparisons and no allocation in the steady state. The result
    goes in the journal per head; the frames themselves carry the per-frame
    values in the index.

    Nothing here is backfilled from a request. A control the driver never
    reported stays absent from the summary and `frames_reporting` says how many
    frames did report it, which is the difference between "constant" and
    "never observed".
    """

    _ATTR = {"ExposureTime": "exposure_time",
             "AnalogueGain": "analogue_gain",
             "DigitalGain": "digital_gain"}

    def __init__(self) -> None:
        self.frames = 0
        self.reporting = dict.fromkeys(CONTROL_KEYS, 0)
        self.first: dict[str, float] = {}
        self.last: dict[str, float] = {}
        self.lo: dict[str, float] = {}
        self.hi: dict[str, float] = {}
        self.changes = dict.fromkeys(CONTROL_KEYS, 0)
        self.black_levels: tuple[int, ...] | None = None

    def note(self, meta: FrameMeta) -> None:
        self.frames += 1
        if self.black_levels is None and meta.black_levels is not None:
            self.black_levels = tuple(meta.black_levels)
        for key, attr in self._ATTR.items():
            value = getattr(meta, attr)
            if value is None:
                continue
            self.reporting[key] += 1
            if key not in self.first:
                self.first[key] = value
                self.lo[key] = self.hi[key] = value
            else:
                if value != self.last[key]:
                    self.changes[key] += 1
                if value < self.lo[key]:
                    self.lo[key] = value
                if value > self.hi[key]:
                    self.hi[key] = value
            self.last[key] = value

    @classmethod
    def from_metas(cls, metas: Iterable[FrameMeta]) -> ControlTracker:
        t = cls()
        for m in metas:
            t.note(m)
        return t

    def report(self) -> dict[str, Any]:
        return {
            "source": "frame metadata (effective), not the request",
            "frames_seen": self.frames,
            "frames_reporting": dict(self.reporting),
            "first": dict(self.first),
            "last": dict(self.last),
            "min": dict(self.lo),
            "max": dict(self.hi),
            "changes": {k: v for k, v in self.changes.items() if v},
            "constant": {k: self.changes[k] == 0
                         for k in CONTROL_KEYS if self.reporting[k]},
            "sensor_black_levels": (None if self.black_levels is None
                                    else list(self.black_levels)),
            "per_frame_in": "the chunk index, under ExposureTime / "
                            "AnalogueGain / DigitalGain on each frame",
        }


# -- reconciliation -------------------------------------------------------


def reconcile_head(summary: dict[str, Any],
                   offered_first: int | None,
                   offered_last: int | None) -> dict[str, Any]:
    """Make every exposed frame nameable, including the ones at the ends.

    A gap interval is bounded by a stored frame on each side, so a frame
    dropped before the first stored frame or after the last one is in no
    interval. Counted by the recorder, absent from every index: a reader
    recomputing from the files finds it "unaccounted", correctly, and the
    journal's own count of zero is then wrong in the one way that matters.

    The recorder knows the first and last sequence number it was OFFERED, so it
    can write those two runs down as gaps with a `kind`. Returned as a block to
    merge into the head summary; `summary` is read, not modified.
    """
    first = summary.get("first_seq")
    last = summary.get("last_seq")
    edge: list[dict[str, Any]] = []
    if first is not None and offered_first is not None and first > offered_first:
        edge.append({"kind": "leading", "first_seq": int(offered_first),
                     "last_seq": int(first) - 1,
                     "frames": int(first) - int(offered_first)})
    if last is not None and offered_last is not None and offered_last > last:
        edge.append({"kind": "trailing", "first_seq": int(last) + 1,
                     "last_seq": int(offered_last),
                     "frames": int(offered_last) - int(last)})
    if first is None and offered_first is not None and offered_last is not None:
        # Nothing stored at all: the entire offered span was dropped.
        edge.append({"kind": "entire", "first_seq": int(offered_first),
                     "last_seq": int(offered_last),
                     "frames": int(offered_last) - int(offered_first) + 1})

    interior = sum(int(g.get("frames", 0)) for g in summary.get("gaps") or [])
    edge_frames = sum(g["frames"] for g in edge)
    stored = int(summary.get("frames_stored", 0))
    span = (int(offered_last) - int(offered_first) + 1
            if offered_first is not None and offered_last is not None else 0)
    unaccounted = max(0, span - stored - interior - edge_frames) if span else 0
    return {
        "offered_first_seq": offered_first,
        "offered_last_seq": offered_last,
        "edge_gaps": edge,
        "dropped_interior": interior,
        "dropped_at_edges": edge_frames,
        "seq_span_offered": span,
        # Recomputed from the index-side figures (stored, gaps, edges), so it is
        # the same arithmetic a reader does from the files. It is NOT a copy of
        # the capture-side counter.
        "unaccounted_from_index": unaccounted,
    }


# -- markers --------------------------------------------------------------


def write_marker(root: Path | str, name: str, payload: dict[str, Any]) -> Path | None:
    """Best-effort durable JSON beside a recording. Never raises.

    A marker exists to explain a failure, so a failure to write it must not
    become a second failure on top of the first; it is logged instead.
    """
    try:
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(payload, indent=2, default=str).encode("utf-8")
        write_durably(path, body)
        verify_size(path, len(body))
        return path
    except Exception:                                      # noqa: BLE001
        log.exception("could not write %s into %s", name, root)
        return None


def mark_aborted(root: Path | str | None, reason: str, *, stage: str,
                 detail: dict[str, Any] | None = None) -> Path | None:
    """Say why a recording directory will never get a journal."""
    if root is None:
        return None
    return write_marker(root, ABORT_NAME, {
        "schema": INTEGRITY_SCHEMA,
        "aborted": True,
        "stage": stage,
        "reason": reason,
        "t_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "detail": detail or {},
        "note": ("This directory has no recording.json because the recording "
                 "never reached a completion journal. Any chunk files in it are "
                 "interrupted writes."),
    })


# -- integrity manifest ---------------------------------------------------


def _expected_npy_bytes(path: Path) -> int | None:
    """Size the .npy header implies, or None when the header is unreadable."""
    from .reader import read_npy_header  # noqa: PLC0415
    try:
        shape, dtype, _fortran, offset = read_npy_header(path)
    except Exception:                                      # noqa: BLE001
        return None
    n = 1
    for s in shape:
        n *= int(s)
    return int(offset + n * dtype.itemsize)


def _walk(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*")
                  if p.is_file() and p.name not in (INTEGRITY_NAME,))


def write_integrity(root: Path | str) -> Path | None:
    """Record the size every recorder-written file had when the recorder let go.

    Sizes, not hashes: hashing a multi-gigabyte recording on the rig at close
    costs minutes of a Pi 5's CPU at the moment the operator wants it back.
    `trilobite-verify --write-checksums` does the hashing, on request.

    For a `.npy` chunk the manifest also records the size its own header
    implies, so a copy that came up short is recognisable from this file alone.
    """
    root = Path(root)
    files: dict[str, Any] = {}
    for p in _walk(root):
        rel = p.relative_to(root).as_posix()
        row: dict[str, Any] = {"bytes": p.stat().st_size}
        if p.suffix == ".npy":
            row["header_implies_bytes"] = _expected_npy_bytes(p)
        files[rel] = row
    return write_marker(root, INTEGRITY_NAME, {
        "schema": INTEGRITY_SCHEMA,
        "t_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "kind": "sizes at the moment the recorder finished",
        "files": files,
    })


# -- software identity ------------------------------------------------------

_SOFTWARE: dict[str, Any] | None = None


def software_identity() -> dict[str, Any]:
    """The git revision of the checkout this process runs from, computed once per process.

    Once per process because the running code is what was imported at start-up: a checkout
    updated afterwards is not what this process executes. `dirty` counts tracked files that
    differ from the revision. Never raises; an unreadable checkout says why.
    """
    global _SOFTWARE
    if _SOFTWARE is not None:
        return dict(_SOFTWARE)
    import subprocess
    root = Path(__file__).resolve().parents[3]
    out: dict[str, Any] = {"source": "git checkout of the running package", "path": str(root),
                           "computed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                           "revision": None, "branch": None, "dirty_files": None}

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                              timeout=5, check=True).stdout.strip()
    try:
        out["revision"] = git("rev-parse", "HEAD")
        out["branch"] = git("rev-parse", "--abbrev-ref", "HEAD")
        status = git("status", "--porcelain", "--untracked-files=no")
        out["dirty_files"] = len([ln for ln in status.splitlines() if ln.strip()])
    except Exception as exc:  # noqa: BLE001 - no git, not a checkout, timeout
        out["error"] = f"{type(exc).__name__}: {exc}"[:300]
    try:
        from importlib.metadata import version
        out["package_version"] = version("trilobitevision")
    except Exception:  # noqa: BLE001
        out["package_version"] = None
    _SOFTWARE = out
    return dict(out)
