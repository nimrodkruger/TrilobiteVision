"""Atomic artifact writes, content fingerprints, stage records and the run lock.

Every published artifact is written to a temporary sibling, flushed, closed,
validated where cheap, then atomically renamed (`os.replace`, which is atomic
on NTFS and POSIX). A crash leaves a `.tmp` file, which is never trusted.

A stage is complete only when `stages/<stage>.json` exists and its recorded
fingerprint (config subset + code version + upstream stage fingerprints +
input content hashes) matches the one recomputed now. Resume skips exactly
those stages.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import numpy as np

from . import ANALYSIS_SCHEMA_VERSION

HASH_CHUNK = 8 << 20


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=_json_default)


def _json_default(o: Any) -> Any:
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.floating):
        return float(o)
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, set):
        return sorted(o)
    raise TypeError(f"not JSON serialisable: {type(o).__name__}")


def fingerprint(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()[:24]


def write_json(path: Path, obj: Any) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    body = json.dumps(obj, indent=1, default=_json_default, allow_nan=True)
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(body)
        fh.flush()
        os.fsync(fh.fileno())
    json.loads(tmp.read_text(encoding="utf-8"))  # validate before publish
    os.replace(tmp, path)
    return path


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def write_npy(path: Path, arr: np.ndarray) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        np.save(fh, arr, allow_pickle=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def write_bytes(path: Path, data: bytes) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(HASH_CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


class HashCache:
    """Content hashes, computed once per (path, size, mtime) and cached.

    Path/mtime are only the cache key; the identity recorded everywhere is the
    content hash. `verify=True` recomputes regardless.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: dict[str, Any] = read_json(self.path) if self.path.exists() else {}

    def get(self, f: Path, verify: bool = False) -> str:
        st = Path(f).stat()
        key = str(Path(f).resolve())
        rec = self.data.get(key)
        if not verify and rec and rec["size"] == st.st_size and rec["mtime_ns"] == st.st_mtime_ns:
            return rec["sha256"]
        digest = sha256_file(f)
        self.data[key] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest}
        return digest

    def save(self) -> None:
        write_json(self.path, self.data)


def environment_record() -> dict[str, Any]:
    import cv2
    import scipy

    versions = {
        "python": platform.python_version(),
        "numpy": np.__version__,
        "scipy": scipy.__version__,
        "opencv": cv2.__version__,
        "platform": platform.platform(),
    }
    return versions


def code_fingerprint() -> str:
    """Hash of this package's source files: the code version of every stage."""
    root = Path(__file__).resolve().parent
    h = hashlib.sha256()
    for p in sorted(root.rglob("*.py")):
        h.update(p.relative_to(root).as_posix().encode())
        h.update(p.read_bytes())
    reader = root.parent / "recording" / "reader.py"
    if reader.exists():
        h.update(reader.read_bytes())
    return h.hexdigest()[:16]


class RunLock:
    """One writer per run directory. Exclusive-create of a lock file."""

    def __init__(self, run_dir: Path):
        self.path = Path(run_dir) / "run.lock"

    def __enter__(self) -> RunLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            info = self.path.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(
                f"{self.path} exists: another process holds this run ({info.strip()}). "
                f"If that process is gone, delete the lock file."
            ) from None
        with os.fdopen(fd, "w") as fh:
            fh.write(f"pid={os.getpid()} t={time.strftime('%Y-%m-%dT%H:%M:%S')}\n")
        return self

    def __exit__(self, *exc: Any) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()


def stage_record_path(run_dir: Path, stage: str) -> Path:
    return Path(run_dir) / "stages" / f"{stage}.json"


def load_stage(run_dir: Path, stage: str) -> dict[str, Any] | None:
    p = stage_record_path(run_dir, stage)
    return read_json(p) if p.exists() else None


def complete_stage(
    run_dir: Path, stage: str, fp: str, summary: dict[str, Any], outputs: list[str]
) -> dict[str, Any]:
    rec = {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "stage": stage,
        "fingerprint": fp,
        "completed": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "code": code_fingerprint(),
        "summary": summary,
        "outputs": outputs,
    }
    write_json(stage_record_path(run_dir, stage), rec)
    return rec


def invalidate_stage(run_dir: Path, stage: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        stage_record_path(run_dir, stage).unlink()


@contextlib.contextmanager
def sqlite_db(path: Path) -> Iterator[sqlite3.Connection]:
    """Short-lived connection, closed on exit (Windows keeps files locked)."""
    con = sqlite3.connect(str(path), timeout=30)
    try:
        con.execute("PRAGMA journal_mode=DELETE")
        yield con
        con.commit()
    finally:
        con.close()


def build_sqlite(final: Path, schema: str, rows: dict[str, list[tuple]]) -> Path:
    """Write a whole SQLite artifact to a temp file, then publish atomically."""
    final = Path(final)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = final.with_name(final.name + ".tmp")
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    with sqlite_db(tmp) as con:
        con.executescript(schema)
        for table, data in rows.items():
            if not data:
                continue
            q = ",".join("?" * len(data[0]))
            con.executemany(f"INSERT INTO {table} VALUES ({q})", data)
    os.replace(tmp, final)
    return final


class Progress:
    """Machine-readable progress lines (JSON) plus a short human line."""

    def __init__(self, run_dir: Path | None, quiet: bool = False):
        self.path = Path(run_dir) / "progress.jsonl" if run_dir else None
        self.quiet = quiet
        self.t0 = time.time()

    def emit(self, stage: str, done: int, total: int, unit: str = "", **extra: Any) -> None:
        el = time.time() - self.t0
        rec = {
            "t": round(el, 2),
            "stage": stage,
            "unit": unit,
            "done": done,
            "total": total,
            "throughput_per_s": round(done / el, 3) if el > 0 else None,
            **extra,
        }
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(canonical_json(rec) + "\n")
        if not self.quiet:
            print(f"[{stage}] {unit} {done}/{total} ({el:.0f}s)", flush=True)
