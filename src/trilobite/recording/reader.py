"""Reading a recording directory back: the library half of `scripts/read_capture.py`.

The script grew the only correct interpretation of the recorder's disk format
(journal + per-head chunk `.npy` + authoritative `.index.json`). The offline
calibration pipeline needs the same interpretation without the script's CLI
behaviour, so it lives here and the script imports it. One parser, not two.

Differences from the script, all additive:

  * Failures are typed exceptions (`RecordingError` and subclasses). The script
    converts them to `SystemExit` with the same messages it always printed.
  * `coordinate_frame="sensor"` yields the native stored pixels with no
    orientation applied. The default stays `"display"`, which is what the
    script has always returned, so no existing caller changes behaviour.
  * `validate_chunk` reconciles each chunk's `.npy` header, its file size and
    its index, so a truncated copy is found before anything reads past its end.
  * `read_frame` reads one frame by seek rather than by memory map. Windows
    refuses to keep many 400 MB maps open at once, and a bounded offline scan
    should not depend on how many the OS tolerates.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

SUPPORTED_RECORDING_SCHEMA = 1

COORDINATE_FRAMES = ("display", "sensor")


class RecordingError(Exception):
    """Base class: a recording that cannot be read as asked."""


class MissingJournalError(RecordingError):
    """No `recording.json`: an interrupted or foreign directory."""


class UnsupportedSchemaError(RecordingError):
    """Written by a newer recorder than this reader understands."""


class NoReadableChunksError(RecordingError):
    """A journal, but no chunk with an index beside it."""


class ChunkIntegrityError(RecordingError):
    """Header, file size and index of one chunk do not reconcile."""


def _stderr(msg: str) -> None:
    print(msg, file=sys.stderr)


@dataclass
class ChunkCheck:
    """What one chunk on disk actually holds, versus what it claims."""

    npy: Path
    header_frames: int
    frame_shape: tuple[int, ...]
    dtype: str
    header_bytes: int
    file_bytes: int
    expected_bytes: int
    index_frames: int
    intact_rows: int          # rows whose every byte is present on disk
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def frame_bytes(self) -> int:
        return int(np.prod(self.frame_shape)) * np.dtype(self.dtype).itemsize

    def as_dict(self) -> dict[str, Any]:
        return {
            "file": self.npy.name, "header_frames": self.header_frames,
            "frame_shape": list(self.frame_shape), "dtype": self.dtype,
            "header_bytes": self.header_bytes, "file_bytes": self.file_bytes,
            "expected_bytes": self.expected_bytes,
            "index_frames": self.index_frames, "intact_rows": self.intact_rows,
            "problems": list(self.problems),
        }


def read_npy_header(path: Path) -> tuple[tuple[int, ...], np.dtype, bool, int]:
    """(shape, dtype, fortran_order, data_offset) without touching the data."""
    with open(path, "rb") as fh:
        version = np.lib.format.read_magic(fh)
        if version == (1, 0):
            shape, fortran, dtype = np.lib.format.read_array_header_1_0(fh)
        else:
            shape, fortran, dtype = np.lib.format.read_array_header_2_0(fh)
        return tuple(int(s) for s in shape), dtype, bool(fortran), fh.tell()


def validate_chunk(npy: Path, index: dict[str, Any]) -> ChunkCheck:
    """Reconcile one chunk's header, size and index. Never raises on bad data.

    Problems are listed, not thrown, because the caller decides policy: normal
    admission rejects the chunk, an explicit salvage mode may admit the rows
    that are physically complete and named by the index.
    """
    file_bytes = npy.stat().st_size
    problems: list[str] = []
    if file_bytes == 0:
        return ChunkCheck(npy, 0, (), "", 0, 0, 0, len(index.get("frames") or []), 0,
                          ["zero-byte file"])
    try:
        shape, dtype, fortran, offset = read_npy_header(npy)
    except Exception as exc:  # noqa: BLE001 - any header failure is the finding
        return ChunkCheck(npy, 0, (), "", 0, file_bytes, 0,
                          len(index.get("frames") or []), 0,
                          [f"unreadable .npy header: {exc}"])
    if fortran:
        problems.append("fortran-ordered array; recorder never writes these")
    if len(shape) != 3:
        problems.append(f"shape {shape} is not (N, H, W)")
        frame_shape: tuple[int, ...] = shape[1:] if shape else ()
    else:
        frame_shape = shape[1:]
    n = shape[0] if shape else 0
    fb = int(np.prod(frame_shape)) * dtype.itemsize if frame_shape else 0
    expected = offset + n * fb
    intact = 0 if fb == 0 else max(0, min(n, (file_bytes - offset) // fb))
    if file_bytes < expected:
        problems.append(
            f"truncated: {file_bytes} bytes on disk, header implies {expected} "
            f"({intact} of {n} rows physically complete)")
    elif file_bytes > expected:
        problems.append(f"{file_bytes - expected} trailing bytes beyond the header's shape")
    idx_frames = len(index.get("frames") or [])
    if idx_frames != n:
        problems.append(f"index names {idx_frames} frames, header declares {n}")
    ishape = index.get("shape")
    if ishape and list(ishape[1:]) != list(frame_shape):
        problems.append(f"index frame shape {ishape[1:]} != header {list(frame_shape)}")
    if index.get("dtype") and np.dtype(index["dtype"]) != dtype:
        problems.append(f"index dtype {index['dtype']} != header {dtype}")
    return ChunkCheck(npy, n, tuple(frame_shape), str(dtype), offset, file_bytes,
                      expected, idx_frames, int(min(intact, idx_frames)), problems)


def read_frame(npy: Path, row: int, check: ChunkCheck | None = None) -> np.ndarray:
    """One stored frame by seek, in native sensor orientation."""
    if check is None:
        shape, dtype, _, offset = read_npy_header(npy)
        frame_shape, dt = shape[1:], dtype
    else:
        frame_shape, dt, offset = check.frame_shape, np.dtype(check.dtype), check.header_bytes
    count = int(np.prod(frame_shape))
    with open(npy, "rb") as fh:
        fh.seek(offset + row * count * dt.itemsize)
        data = np.fromfile(fh, dtype=dt, count=count)
    if data.size != count:
        raise ChunkIntegrityError(f"{npy.name}: row {row} is not fully present on disk")
    return data.reshape(frame_shape)


@dataclass
class Recording:
    """One recording directory: its journal, its heads, its losses."""

    path: Path
    journal: dict[str, Any] = field(default_factory=dict)
    heads: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    coordinate_frame: str = "display"
    warn: Callable[[str], None] = field(default=_stderr, repr=False)

    @property
    def kind(self) -> str:
        return str(self.journal.get("kind") or "unknown")

    @property
    def plan(self) -> dict[str, Any]:
        return self.journal.get("plan") or {}

    @property
    def complete(self) -> bool:
        """A burst journal has no `complete` key; its presence IS completion."""
        return bool(self.journal.get("complete", self.kind == "burst"))

    @property
    def validity_ceiling(self) -> str:
        return str(self.plan.get("validity_ceiling") or "unknown")

    @property
    def pixels_oriented(self) -> bool:
        """Were the stored pixels already turned when they were written?

        The journal states this explicitly, including when it is False, so an
        absent key is never read as "nothing to do". A recording from the
        picamera2 path stores sensor-frame pixels and this is False; one from
        an offline backend went through `capture_full`, which orients, and this
        is True. Applying the transform twice is a silent error, which is why
        the flag exists rather than being inferred from the rotation being
        non-zero.
        """
        return bool(self.plan.get("pixels_oriented", False))

    def orientation(self, cam_id: str) -> dict[str, Any]:
        """The transform this reader must APPLY. Empty when already applied,
        and always empty in the sensor coordinate frame."""
        if self.pixels_oriented or self.coordinate_frame == "sensor":
            return {}
        return (self.plan.get("orientation") or {}).get(cam_id, {})

    def orientation_recorded(self, cam_id: str) -> dict[str, Any]:
        """What the camera's orientation was, applied or not. For reporting."""
        return (self.plan.get("orientation") or {}).get(cam_id, {})

    def head_summary(self, cam_id: str) -> dict[str, Any]:
        return (self.journal.get("heads") or {}).get(cam_id, {})

    # -- the frames ------------------------------------------------------

    def frames(self, cam_id: str) -> Iterator[tuple[dict[str, Any], np.ndarray]]:
        """Yield `(record, pixels)` in stored order, in this reader's frame.

        Memory-mapped, so a 57 GB recording can be stepped through on a laptop:
        `np.load(..., mmap_mode="r")` reads the header and nothing else, and
        each frame is faulted in as it is touched.

        `record` is the index entry, which carries the sequence number **as
        exposed**. Callers that care about timing must use `record["seq"]` and
        `record["sensor_timestamp"]`, never the position in this generator.
        """
        for chunk in self.heads.get(cam_id, []):
            arr = np.load(chunk["npy"], mmap_mode="r")
            records = chunk["index"].get("frames") or []
            if len(records) != arr.shape[0]:
                self.warn(f"warning: {Path(chunk['npy']).name} holds "
                          f"{arr.shape[0]} frames and its index names "
                          f"{len(records)}. The index is authoritative; the extra "
                          f"rows are an interrupted write.")
            for i, record in enumerate(records[: arr.shape[0]]):
                yield record, apply_orientation(
                    np.asarray(arr[i]), self.orientation(cam_id))
            del arr

    def frame_at(self, cam_id: str, seq: int):
        """One frame by its EXPOSED sequence number, or None if it was dropped."""
        for record, pixels in self.frames(cam_id):
            if int(record["seq"]) == int(seq):
                return record, pixels
        return None

    def check_chunks(self, cam_id: str) -> list[ChunkCheck]:
        return [validate_chunk(Path(c["npy"]), c["index"]) for c in self.heads.get(cam_id, [])]

    def accounting(self) -> dict[str, Any]:
        """Kept, dropped and unaccounted, recomputed from the files.

        Recomputed rather than read out of the journal, deliberately. The
        journal says what the rig believed; this says what is on the disk, and
        the acceptance criterion for the whole stage is that they agree.
        """
        out: dict[str, Any] = {"heads": {}, "unaccounted": 0}
        for cam_id in sorted(self.heads):
            seqs: list[int] = []
            for chunk in self.heads[cam_id]:
                seqs.extend(int(f["seq"]) for f in chunk["index"].get("frames") or [])
            summary = self.head_summary(cam_id)
            exposed_claimed = int(summary.get("frames_exposed") or 0)
            exposed_seen = (seqs[-1] - seqs[0] + 1) if seqs else 0
            gaps = []
            for a, b in zip(seqs, seqs[1:], strict=False):
                if b > a + 1:
                    gaps.append((a + 1, b - 1))
            # Frames dropped before the first or after the last stored frame are
            # in no interval of the index. A journal from this version names the
            # first and last sequence number the head was offered, so those two
            # runs can be recomputed from the files and counted -- they were the
            # "unaccounted" frames a real recording reported while its own
            # journal said none. An older journal has no such keys and is read
            # as before.
            off_first = summary.get("offered_first_seq")
            off_last = summary.get("offered_last_seq")
            leading = (seqs[0] - int(off_first)
                       if seqs and off_first is not None and seqs[0] > int(off_first)
                       else 0)
            trailing = (int(off_last) - seqs[-1]
                        if seqs and off_last is not None and int(off_last) > seqs[-1]
                        else 0)
            checks = self.check_chunks(cam_id)
            row = {
                "dropped_at_edges": leading + trailing,
                "leading_dropped": leading,
                "trailing_dropped": trailing,
                # Rows whose every byte is on disk, as against rows the index
                # names. They differ when a copy came up short.
                "rows_physically_intact": sum(c.intact_rows for c in checks),
                "chunk_problems": {c.npy.name: list(c.problems)
                                   for c in checks if c.problems},
                "stored_on_disk": len(seqs),
                "stored_claimed": int(summary.get("frames_stored") or 0),
                "exposed_claimed": exposed_claimed,
                "exposed_span": exposed_seen,
                "dropped_claimed": int(summary.get("frames_dropped") or 0),
                "dropped_in_gaps": sum(b - a + 1 for a, b in gaps),
                "gaps": len(gaps),
                "longest_gap_frames": max((b - a + 1 for a, b in gaps), default=0),
                "first_seq": seqs[0] if seqs else None,
                "last_seq": seqs[-1] if seqs else None,
            }
            # A frame the rig says it exposed that is neither on the disk nor
            # inside a gap. This is the number the stage's acceptance criterion
            # is written against, and it is checked here rather than trusted.
            row["unaccounted"] = max(
                0, exposed_claimed - len(seqs) - row["dropped_in_gaps"]
                - row["dropped_at_edges"]) \
                if exposed_claimed else 0
            row["agrees"] = (row["stored_on_disk"] == row["stored_claimed"]
                             and row["unaccounted"] == 0
                             and not row["chunk_problems"])
            out["heads"][cam_id] = row
            out["unaccounted"] += row["unaccounted"]
        out["agrees"] = all(h["agrees"] for h in out["heads"].values())
        return out

    def inter_head_offset_ms(self) -> np.ndarray | None:
        """Nearest-neighbour SensorTimestamp difference, for exactly two heads.

        The honest statement of this rig's stereo timing, and the reason the
        journal refuses to claim synchronisation: these sensors are
        free-running, so this is a distribution rather than a number.
        """
        if len(self.heads) != 2:
            return None
        stamps = []
        for cam_id in sorted(self.heads):
            t = [f.get("sensor_timestamp") for chunk in self.heads[cam_id]
                 for f in (chunk["index"].get("frames") or [])]
            t = np.array([v for v in t if v is not None], dtype=np.int64)
            if t.size == 0:
                return None
            stamps.append(t)
        a, b = stamps
        if b.size < 2:
            return (a - b[0]) / 1e6
        idx = np.searchsorted(b, a).clip(1, b.size - 1)
        left, right = b[idx - 1], b[idx]
        pick = np.where(np.abs(a - left) <= np.abs(a - right), left, right)
        return (a - pick) / 1e6


def apply_orientation(pixels: np.ndarray, orient: dict[str, Any]) -> np.ndarray:
    """Rotate and flip stored sensor pixels into the frame the operator saw.

    The same order the rig uses at acquisition: rotate clockwise first, then
    the mirrors, so "flip horizontal" means "flip what I am looking at" rather
    than "flip the sensor". Getting the order wrong is wrong only for the two
    combinations that include a quarter turn AND a mirror, which is exactly the
    kind of error that survives a casual check.
    """
    out = pixels
    turns = (int(orient.get("rotate_deg") or 0) // 90) % 4
    if turns:
        # Clockwise as seen in the image, which is k=-turns for np.rot90.
        out = np.rot90(out, k=-turns)
    if orient.get("flip_horizontal"):
        out = out[:, ::-1]
    if orient.get("flip_vertical"):
        out = out[::-1, :]
    return np.ascontiguousarray(out)


def is_recording(path: Path) -> bool:
    return (Path(path) / "recording.json").exists()


def open_recording(path: Path, coordinate_frame: str = "display",
                   warn: Callable[[str], None] = _stderr,
                   require_chunks: bool = True) -> Recording:
    """Open a recording directory. Raises `RecordingError` subclasses.

    `require_chunks=False` returns a Recording with no heads instead of raising,
    for inventories that must report an empty recording rather than stop.
    """
    if coordinate_frame not in COORDINATE_FRAMES:
        raise ValueError(f"coordinate_frame must be one of {COORDINATE_FRAMES}")
    path = Path(path)
    jpath = path / "recording.json"
    if not jpath.exists():
        raise MissingJournalError(f"{path}: no recording.json journal")
    if jpath.stat().st_size == 0:
        raise MissingJournalError(f"{path}: recording.json is empty")
    journal = json.loads(jpath.read_text(encoding="utf-8"))

    schema = journal.get("schema")
    if schema is not None and int(schema) > SUPPORTED_RECORDING_SCHEMA:
        raise UnsupportedSchemaError(
            f"{path.name}: recording schema {schema}, and this reader "
            f"understands up to {SUPPORTED_RECORDING_SCHEMA}. Refused rather "
            f"than half-read -- update the reader from the commit that wrote "
            f"the recording.")

    rec = Recording(path=path, journal=journal, coordinate_frame=coordinate_frame, warn=warn)
    for head_dir in sorted(p for p in path.iterdir() if p.is_dir()):
        chunks = []
        for npy in sorted(head_dir.glob("*.npy")):
            index_path = npy.with_suffix(".index.json")
            if not index_path.exists():
                # A chunk with no index is an interrupted write. It is NOT
                # readable as data: without the index there is no record of
                # which exposures those frames were, so treating them as
                # consecutive would invent a timeline.
                warn(f"warning: {npy.name} has no index beside it. It is an "
                     f"interrupted write and is being skipped -- its frames "
                     f"cannot be placed in time.")
                continue
            chunks.append({
                "npy": npy,
                "index": json.loads(index_path.read_text(encoding="utf-8")),
            })
        if chunks:
            rec.heads[head_dir.name] = chunks
    if not rec.heads and require_chunks:
        raise NoReadableChunksError(f"{path}: a journal, but no readable chunks under it")
    return rec
