"""Stage A: inventory and admission (architecture section 6A).

Each recording is inventoried separately. For every head: reconcile journal,
index lengths, `.npy` headers and file sizes; detect duplicate/non-monotonic
sequence numbers, clock resets, missing timestamps and truncated chunks;
compute the actual covered duration and gaps. Planned duration is planning
metadata only.

Admission is per frame and recorded with its reason. Science admission is not
optical quality; that is the quality stage's job.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from ..recording.reader import (
    MissingJournalError,
    NoReadableChunksError,
    RecordingError,
    open_recording,
)
from .artifacts import HashCache, build_sqlite, write_json
from .context import RunContext
from .ingest import sensor_ts_ns, t_mono_ns, t_wall_ns

SCHEMA = """
CREATE TABLE recordings (session_id TEXT PRIMARY KEY, path TEXT, role TEXT,
  calibration_group TEXT, status TEXT, reason TEXT, complete INTEGER,
  stop_reason TEXT, journal_duration_s REAL, nominal_duration_s REAL,
  planned_duration_s REAL, fps_requested REAL, pixels_oriented INTEGER,
  heads TEXT, accounting_agrees INTEGER, synchronised INTEGER);
CREATE TABLE heads (session_id TEXT, camera_id TEXT, status TEXT, reason TEXT,
  frames_indexed INTEGER, frames_admitted INTEGER, frames_rejected INTEGER,
  first_seq INTEGER, last_seq INTEGER, gaps INTEGER, longest_gap_frames INTEGER,
  covered_s REAL, journal_stored INTEGER, journal_exposed INTEGER, unaccounted INTEGER,
  height INTEGER, width INTEGER, dtype TEXT, orientation_recorded TEXT,
  exposure_us REAL, analogue_gain REAL, exposure_note TEXT, clock_domain TEXT,
  clock_resets INTEGER, duplicate_seqs INTEGER, missing_sensor_ts INTEGER,
  PRIMARY KEY (session_id, camera_id));
CREATE TABLE chunks (session_id TEXT, camera_id TEXT, file TEXT, path TEXT,
  ok INTEGER, header_frames INTEGER, index_frames INTEGER, intact_rows INTEGER,
  file_bytes INTEGER, expected_bytes INTEGER, problems TEXT, admitted_rows INTEGER,
  incomplete INTEGER);
CREATE TABLE frames (session_id TEXT, camera_id TEXT, seq INTEGER, chunk_file TEXT,
  chunk_path TEXT, row INTEGER, height INTEGER, width INTEGER, dtype TEXT,
  t_mono_ns INTEGER, t_wall_ns INTEGER, sensor_ts_ns INTEGER, validity TEXT,
  observed_max INTEGER, calibration_group TEXT, admitted INTEGER, note TEXT,
  PRIMARY KEY (session_id, camera_id, seq));
CREATE INDEX frames_sc ON frames (session_id, camera_id, admitted);
"""


def run(ctx: RunContext) -> dict[str, Any]:
    ds = ctx.dataset
    adm = ctx.cfg.admission
    hashes = HashCache(ctx.path("cache", "content-hashes.json"))
    rec_rows, head_rows, chunk_rows, frame_rows = [], [], [], []
    manifest: dict[str, Any] = {"recordings": {}, "hash_algorithm": "sha256"}
    warnings: list[str] = []

    for si, s in enumerate(ds.m.sessions):
        ctx.progress.emit("inventory", si, len(ds.m.sessions), "recordings", session=s.id)
        path = ds.resolve(s.path)
        mrec: dict[str, Any] = {"path": str(path), "files": {}}
        manifest["recordings"][s.id] = mrec
        try:
            rec = open_recording(
                path, coordinate_frame="sensor", warn=warnings.append, require_chunks=True
            )
        except (MissingJournalError, NoReadableChunksError) as exc:
            reason = str(exc)
            if path.exists() and any(path.iterdir()):
                listing = sorted(str(p.relative_to(path)) for p in path.rglob("*"))
                reason += f" (directory holds: {listing or 'nothing'})"
            rec_rows.append(
                (
                    s.id,
                    str(path),
                    s.role,
                    s.calibration_group,
                    "rejected",
                    reason,
                    None,
                    None,
                    None,
                    s.nominal_duration_s,
                    None,
                    None,
                    None,
                    "",
                    None,
                    None,
                )
            )
            mrec["status"] = "rejected"
            mrec["reason"] = reason
            continue
        except RecordingError as exc:
            rec_rows.append(
                (
                    s.id,
                    str(path),
                    s.role,
                    s.calibration_group,
                    "rejected",
                    str(exc),
                    None,
                    None,
                    None,
                    s.nominal_duration_s,
                    None,
                    None,
                    None,
                    "",
                    None,
                    None,
                )
            )
            mrec["status"] = "rejected"
            mrec["reason"] = str(exc)
            continue

        jpath = path / "recording.json"
        mrec["files"]["recording.json"] = hashes.get(jpath)
        plan = rec.plan
        acct = rec.accounting()
        cams = s.cameras or sorted(rec.heads)
        rec_rows.append(
            (
                s.id,
                str(path),
                s.role,
                s.calibration_group,
                "admitted",
                "",
                int(rec.complete),
                rec.journal.get("stop_reason"),
                rec.journal.get("duration_s"),
                s.nominal_duration_s,
                plan.get("duration_s"),
                plan.get("fps"),
                int(rec.pixels_oriented),
                ",".join(cams),
                int(bool(acct.get("agrees"))),
                int(bool(rec.journal.get("synchronised", False))),
            )
        )
        if not rec.complete:
            warnings.append(
                f"{s.id}: journal says complete=false "
                f"(stop_reason={rec.journal.get('stop_reason')!r}); "
                f"only the intact indexed subset is used"
            )

        for cam in cams:
            if cam not in rec.heads:
                head_rows.append(
                    (
                        s.id,
                        cam,
                        "rejected",
                        "no readable chunks for this head",
                        0,
                        0,
                        0,
                        None,
                        None,
                        0,
                        0,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        "{}",
                        None,
                        None,
                        "",
                        "",
                        0,
                        0,
                        0,
                    )
                )
                continue
            seen: set[int] = set()
            dup = resets = miss_ts = 0
            last_t = None
            admitted = rejected = 0
            seqs_adm: list[int] = []
            ts_adm: list[int] = []
            shape = (None, None)
            dtype = None
            for chunk, check in zip(rec.heads[cam], rec.check_chunks(cam), strict=True):
                ctx.source.register(check)
                npy = Path(chunk["npy"])
                mrec["files"][f"{cam}/{npy.name}"] = (
                    hashes.get(npy) if npy.stat().st_size else "empty"
                )
                ipath = npy.with_suffix(".index.json")
                mrec["files"][f"{cam}/{ipath.name}"] = hashes.get(ipath)
                if check.frame_shape:
                    shape = check.frame_shape
                    dtype = check.dtype
                records = chunk["index"].get("frames") or []
                if check.ok:
                    limit, note, incomplete = len(records), "", 0
                elif (
                    adm.salvage == "intact_rows"
                    and check.intact_rows > 0
                    and all("truncated" in p for p in check.problems)
                ):
                    limit, incomplete = check.intact_rows, 1
                    note = f"salvaged: {'; '.join(check.problems)}"
                else:
                    limit, incomplete = 0, 1
                    note = f"chunk rejected: {'; '.join(check.problems)}"
                chunk_rows.append(
                    (
                        s.id,
                        cam,
                        npy.name,
                        str(npy),
                        int(check.ok),
                        check.header_frames,
                        check.index_frames,
                        check.intact_rows,
                        check.file_bytes,
                        check.expected_bytes,
                        "; ".join(check.problems),
                        limit,
                        incomplete,
                    )
                )
                if check.problems:
                    warnings.append(
                        f"{s.id}/{cam}/{npy.name}: {'; '.join(check.problems)} -> "
                        + (f"admitted {limit} intact rows (salvage)" if limit else "rejected")
                    )
                for row, r in enumerate(records):
                    seq = int(r["seq"])
                    ok = row < limit
                    why = note if ok else (note or "")
                    if not ok and not why:
                        why = "row not physically present"
                    if seq in seen:
                        dup += 1
                        ok, why = False, "duplicate seq"
                    seen.add(seq)
                    tm = t_mono_ns(r)
                    if tm is not None and last_t is not None and tm <= last_t:
                        resets += 1
                        why = (why + "; " if why else "") + "clock not increasing"
                        ok = False
                    if tm is not None:
                        last_t = tm
                    sts = sensor_ts_ns(r)
                    if sts is None:
                        miss_ts += 1
                    validity = str(r.get("validity") or "missing")
                    if validity not in adm.allow_validity:
                        ok = False
                        why = (why + "; " if why else "") + f"validity {validity!r} not admitted"
                    if ok:
                        admitted += 1
                        seqs_adm.append(seq)
                        ts_adm.append(sts if sts is not None else (tm or 0))
                    else:
                        rejected += 1
                    frame_rows.append(
                        (
                            s.id,
                            cam,
                            seq,
                            npy.name,
                            str(npy),
                            row,
                            shape[0],
                            shape[1],
                            dtype,
                            tm,
                            t_wall_ns(r),
                            sts,
                            validity,
                            r.get("observed_max"),
                            s.calibration_group,
                            int(ok),
                            why,
                        )
                    )
            gaps = [(a, b) for a, b in zip(seqs_adm, seqs_adm[1:], strict=False) if b > a + 1]
            covered = (ts_adm[-1] - ts_adm[0]) / 1e9 if len(ts_adm) > 1 else 0.0
            summ = rec.head_summary(cam)
            hacct = acct["heads"].get(cam, {})
            orient = rec.orientation_recorded(cam)
            head_rows.append(
                (
                    s.id,
                    cam,
                    "admitted" if admitted else "rejected",
                    "" if admitted else "no admissible frames",
                    admitted + rejected,
                    admitted,
                    rejected,
                    seqs_adm[0] if seqs_adm else None,
                    seqs_adm[-1] if seqs_adm else None,
                    len(gaps),
                    max((b - a - 1 for a, b in gaps), default=0),
                    covered,
                    summ.get("frames_stored"),
                    summ.get("frames_exposed"),
                    hacct.get("unaccounted"),
                    shape[0],
                    shape[1],
                    dtype,
                    _j(orient),
                    None,
                    None,
                    "exposure/gain not recorded in the recording journal; "
                    "left null (not inferred from brightness)",
                    "sensor_timestamp ns (per-head sensor clock); t_mono = host "
                    "monotonic, shared by heads on one host",
                    resets,
                    dup,
                    miss_ts,
                )
            )

    hashes.save()
    build_sqlite(
        ctx.path("inventory.sqlite"),
        SCHEMA,
        {"recordings": rec_rows, "heads": head_rows, "chunks": chunk_rows, "frames": frame_rows},
    )
    manifest["warnings"] = warnings
    write_json(ctx.path("source-manifest.json"), manifest)
    n_adm = sum(r[15] for r in frame_rows)
    return {
        "recordings": len(rec_rows),
        "recordings_admitted": sum(1 for r in rec_rows if r[4] == "admitted"),
        "recordings_rejected": [
            {"session": r[0], "reason": r[5]} for r in rec_rows if r[4] != "admitted"
        ],
        "frames_indexed": len(frame_rows),
        "frames_admitted": int(n_adm),
        "frames_rejected": len(frame_rows) - int(n_adm),
        "salvaged_chunks": sum(1 for c in chunk_rows if not c[4] and c[11] > 0),
        "rejected_chunks": sum(1 for c in chunk_rows if not c[4] and c[11] == 0),
        "warnings": warnings,
    }


def _j(obj: Any) -> str:
    import json

    return json.dumps(obj, sort_keys=True)


def heads(ctx: RunContext) -> list[dict[str, Any]]:
    from .artifacts import sqlite_db
    from .context import _dict_factory

    with sqlite_db(ctx.path("inventory.sqlite")) as con:
        con.row_factory = _dict_factory
        return con.execute(
            "SELECT * FROM heads WHERE status='admitted' ORDER BY session_id, camera_id"
        ).fetchall()


def recordings(ctx: RunContext) -> list[dict[str, Any]]:
    from .artifacts import sqlite_db
    from .context import _dict_factory

    with sqlite_db(ctx.path("inventory.sqlite")) as con:
        con.row_factory = _dict_factory
        return con.execute("SELECT * FROM recordings ORDER BY session_id").fetchall()


def seq_times(frames: list[dict[str, Any]]) -> np.ndarray:
    """Seconds relative to the first frame, preferring the sensor clock."""
    t = np.array(
        [f["sensor_ts_ns"] if f["sensor_ts_ns"] is not None else f["t_mono_ns"] for f in frames],
        dtype=np.float64,
    )
    return (t - t[0]) / 1e9 if t.size else t
