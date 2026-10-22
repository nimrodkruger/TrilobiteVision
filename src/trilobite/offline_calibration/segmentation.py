"""Stage B2: sequence boundaries, stationary holds, operator overrides.

Per recording and camera, from the quality table:

* a **sequence** is a run of stored frames with no recorded gap longer than
  `max_gap_s` (dropped frames below that are tolerated; above it the scene
  may have changed unobserved). Sequences never cross recordings.
* each frame is `dark` (no illuminated target signal), `stationary`
  (content shift from the previous frame <= `still_shift_px` with a normal
  correlation peak), `moving` (>= `moving_shift_px`) or `unknown`
  (between, content changed, or no predecessor to compare against);
* a **hold** is a run of >= `min_hold_frames` lit stationary frames inside
  one sequence.

Holds of the two cameras that overlap on the shared host monotonic clock are
listed as candidate joint holds. Free-running heads make that a candidate
only: a common board pose additionally needs both cameras genuinely still.

Overrides live in a separate reviewed file and are recorded with who/what
supplied them; they never edit the measured classification in place.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from .artifacts import read_json, write_json
from .context import RunContext
from .quality import load as load_quality


def classify(q: list[dict[str, Any]], spec) -> list[str]:
    out = []
    for r in q:
        if not r["lit"]:
            out.append("dark")
        elif r["shift_px"] is None:
            out.append("unknown")
        elif r["shift_px"] >= spec.moving_shift_px:
            out.append("moving")
        elif r["corr_peak"] < spec.min_corr:
            out.append("unknown")  # content changed: entry, exit, rotation or blur
        elif r["shift_px"] <= spec.still_shift_px:
            out.append("stationary")
        else:
            out.append("unknown")
    return out


def _runs(labels: list[str]) -> list[tuple[int, int, str]]:
    runs = []
    s = 0
    for n in range(1, len(labels) + 1):
        if n == len(labels) or labels[n] != labels[s]:
            runs.append((s, n, labels[s]))
            s = n
    return runs


def _drift_limited(
    q: list[dict[str, Any]],
    s0: int,
    s1: int,
    limit: float,
) -> list[tuple[int, int, float]]:
    """Split a stationary run so cumulative content drift stays within `limit` px.

    Per-frame shifts below the stationary threshold still add up; a stack
    over a slow creep would average a moving target.
    """
    out = []
    a = s0
    cu = cv = 0.0
    worst = 0.0
    for n in range(s0 + 1, s1):
        cu += q[n]["shift_u"] or 0.0
        cv += q[n]["shift_v"] or 0.0
        d = float(np.hypot(cu, cv))
        if d > limit:
            out.append((a, n, worst))
            a, cu, cv, worst = n, 0.0, 0.0, 0.0
        else:
            worst = max(worst, d)
    out.append((a, s1, worst))
    return out


def segment_head(
    q: list[dict[str, Any]],
    frames_tmono: dict[int, int],
    spec,
    sid: str,
    cam: str,
    overrides: list[dict[str, Any]],
) -> dict[str, Any]:
    labels = classify(q, spec)
    measured = list(labels)
    applied = []
    for o in overrides:
        if o["session_id"] != sid or o["camera_id"] != cam:
            continue
        for n, r in enumerate(q):
            if o["seq_start"] <= r["seq"] <= o["seq_end"]:
                labels[n] = o["kind"]
        applied.append(o)
    # The first frame of a stationary run has no difference to its stationary
    # successor yet; a frame followed by a stationary one with a small diff
    # is part of the same still scene.
    for n in range(len(labels) - 1):
        if (
            labels[n] == "unknown"
            and labels[n + 1] == "stationary"
            and q[n]["lit"]
            and (q[n + 1]["gap_before_s"] or 0) <= spec.max_gap_s
        ):
            labels[n] = "stationary"
    seq_bounds = [0]
    for n in range(1, len(q)):
        if q[n]["gap_before_s"] is None or q[n]["gap_before_s"] > spec.max_gap_s:
            seq_bounds.append(n)
    seq_bounds.append(len(q))
    sequences, holds, segments = [], [], []
    for k in range(len(seq_bounds) - 1):
        a, b = seq_bounds[k], seq_bounds[k + 1]
        seq_id = f"{sid}/{cam}/S{k:02d}"
        sequences.append(
            {
                "sequence_id": seq_id,
                "first_seq": q[a]["seq"],
                "last_seq": q[b - 1]["seq"],
                "frames": b - a,
                "t_start_s": q[a]["t_s"],
                "t_end_s": q[b - 1]["t_s"],
                "boundary_reason": "recording start"
                if a == 0
                else f"gap {q[a]['gap_before_s']:.3f}s > {spec.max_gap_s}s",
            }
        )
        for s0, s1, lab in _runs(labels[a:b]):
            s0 += a
            s1 += a
            mr = [q[n]["shift_px"] for n in range(s0, s1) if q[n]["shift_px"] is not None]
            seg = {
                "sequence_id": seq_id,
                "kind": lab,
                "first_seq": q[s0]["seq"],
                "last_seq": q[s1 - 1]["seq"],
                "frames": s1 - s0,
                "seqs": [q[n]["seq"] for n in range(s0, s1)],
                "t_start_s": q[s0]["t_s"],
                "t_end_s": q[s1 - 1]["t_s"],
                "evidence": {
                    "shift_px_median": float(np.median(mr)) if mr else None,
                    "signal_snr_median": float(
                        np.median([q[n]["signal_snr"] for n in range(s0, s1)])
                    ),
                },
                "overridden": any(measured[n] != labels[n] for n in range(s0, s1)),
            }
            segments.append(seg)
            if lab == "stationary":
                for h0, h1, drift in _drift_limited(q, s0, s1, spec.max_hold_drift_px):
                    if h1 - h0 < spec.min_hold_frames:
                        continue
                    hid = f"{sid}/{cam}/H{len(holds):03d}"
                    tm = [frames_tmono[q[n]["seq"]] for n in range(h0, h1)]
                    holds.append(
                        {
                            **seg,
                            "first_seq": q[h0]["seq"],
                            "last_seq": q[h1 - 1]["seq"],
                            "frames": h1 - h0,
                            "seqs": [q[n]["seq"] for n in range(h0, h1)],
                            "t_start_s": q[h0]["t_s"],
                            "t_end_s": q[h1 - 1]["t_s"],
                            "hold_id": hid,
                            "max_drift_px": drift,
                            "t_mono_ns": [int(min(tm)), int(max(tm))],
                        }
                    )
    counts = {k: labels.count(k) for k in ("dark", "stationary", "moving", "unknown")}
    return {
        "sequences": sequences,
        "segments": segments,
        "holds": holds,
        "frame_labels": dict(zip([r["seq"] for r in q], labels, strict=True)),
        "counts": counts,
        "overrides_applied": applied,
    }


def run(ctx: RunContext, heads: list[tuple[str, str]]) -> dict[str, Any]:
    spec = ctx.cfg.quality
    ov_path = ctx.dataset.resolve(ctx.cfg.segmentation_overrides)
    overrides = read_json(ov_path).get("intervals", []) if ov_path else []
    for o in overrides:
        if not o.get("supplied_by"):
            raise ValueError(f"segmentation override {o} lacks supplied_by")
    out: dict[str, Any] = {
        "schema_version": 1,
        "spec": spec.model_dump(),
        "heads": {},
        "overrides_file": str(ov_path) if ov_path else None,
    }
    for sid, cam in heads:
        q = load_quality(ctx, sid, cam)
        tm = {f["seq"]: f["t_mono_ns"] for f in ctx.frames(sid, cam)}
        out["heads"][f"{sid}/{cam}"] = segment_head(q, tm, spec, sid, cam, overrides)
    # candidate joint holds across cameras of the same recording
    joint = []
    sids = sorted({s for s, _ in heads})
    for sid in sids:
        hl = out["heads"].get(f"{sid}/left", {}).get("holds", [])
        hr = out["heads"].get(f"{sid}/right", {}).get("holds", [])
        for a in hl:
            for b in hr:
                lo = max(a["t_mono_ns"][0], b["t_mono_ns"][0])
                hi = min(a["t_mono_ns"][1], b["t_mono_ns"][1])
                if hi > lo:
                    joint.append(
                        {
                            "session_id": sid,
                            "left": a["hold_id"],
                            "right": b["hold_id"],
                            "overlap_s": (hi - lo) / 1e9,
                            "clock": "host t_mono (both heads on one host)",
                            "status": "candidate",
                        }
                    )
    out["joint_holds"] = joint
    write_json(ctx.path("segments.json"), out)
    return {k: {"holds": len(v["holds"]), **v["counts"]} for k, v in out["heads"].items()} | {
        "joint_hold_candidates": len(joint)
    }
