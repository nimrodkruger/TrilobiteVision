"""Stage D: coverage summaries and immutable data splits (architecture 6D).

Coverage is reported twice, never conflated:

* `identified`  -- accepted observations with board IDs (what a fit can use)
* `detected`    -- grid corners of any identity status (what the optics show)

Local-pixel coverage divides each retained box into `BINS x BINS` cells; the
denominator counts only cells containing valid (illuminated, in-ROI) pixels,
so missing calibration is never mistaken for good coverage.

Splits are by **group**: a hold (its stack and member frames) or, for
frame views, the sequence they belong to. Groups of the two cameras that
overlap in host time are merged so every sensor of a moment lands in one
split. With >= 3 sessions holding identified observations whole sessions
are reserved (strong independence); otherwise groups are split within
recordings and labelled as the weaker independence it is. Once written,
`split.json` is never overwritten by a run: a changed pool needs an explicit
new split.
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np

from .artifacts import fingerprint, read_json, sqlite_db, write_json, write_npy
from .context import RunContext, _dict_factory
from .preprocessing import load_views
from .rois import load_masks, load_roi

BINS = 6


def coverage(ctx: RunContext, heads: list[tuple[str, str]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    with sqlite_db(ctx.path("observations.sqlite")) as con:
        con.row_factory = _dict_factory
        for sid, cam in heads:
            roi = load_roi(ctx, sid, cam)
            valid = load_masks(ctx, sid, cam)["valid"]
            rows = con.execute(
                "SELECT lenslet_id, u, v, status FROM observations WHERE "
                "session_id=? AND camera_id=? AND status IN ('accepted','ambiguous')",
                (sid, cam),
            ).fetchall()
            by = {}
            for r in rows:
                by.setdefault(r["lenslet_id"], []).append(r)
            per = {}
            grid_id = np.zeros((len(roi["boxes_obj"]), BINS, BINS), np.int32)
            grid_det = np.zeros_like(grid_id)
            denom = np.zeros((len(roi["boxes_obj"]), BINS, BINS), bool)
            for k, b in enumerate(roi["boxes_obj"]):
                side_u, side_v = b.u1 - b.u0, b.v1 - b.v0
                vb = valid[b.v0 : b.v1, b.u0 : b.u1]
                for bi in range(BINS):
                    for bj in range(BINS):
                        cell = vb[
                            bj * side_v // BINS : (bj + 1) * side_v // BINS,
                            bi * side_u // BINS : (bi + 1) * side_u // BINS,
                        ]
                        denom[k, bj, bi] = bool(cell.any())
                for r in by.get(b.lenslet_id, []):
                    bi = min(BINS - 1, int((r["u"] - b.u0) * BINS / side_u))
                    bj = min(BINS - 1, int((r["v"] - b.v0) * BINS / side_v))
                    grid_det[k, bj, bi] += 1
                    if r["status"] == "accepted":
                        grid_id[k, bj, bi] += 1
                nd = int(denom[k].sum())
                per[b.lenslet_id] = {
                    "i": b.i,
                    "j": b.j,
                    "identified": int(grid_id[k].sum()),
                    "detected": int(grid_det[k].sum()),
                    "bins_valid": nd,
                    "bins_identified": int(((grid_id[k] > 0) & denom[k]).sum()),
                    "bins_detected": int(((grid_det[k] > 0) & denom[k]).sum()),
                }
            base = ctx.path("coverage", sid, cam)
            write_npy(base / "bins_identified.npy", grid_id)
            write_npy(base / "bins_detected.npy", grid_det)
            write_npy(base / "bins_valid.npy", denom)
            tot_valid = int(denom.sum())
            out[f"{sid}/{cam}"] = {
                "lenslets": len(per),
                "lenslets_identified": sum(1 for p in per.values() if p["identified"]),
                "lenslets_detected": sum(1 for p in per.values() if p["detected"]),
                "local_bins_valid": tot_valid,
                "local_bin_fraction_identified": float(((grid_id > 0) & denom).sum() / tot_valid)
                if tot_valid
                else 0.0,
                "local_bin_fraction_detected": float(((grid_det > 0) & denom).sum() / tot_valid)
                if tot_valid
                else 0.0,
                "per_lenslet": per,
            }
    write_json(ctx.path("coverage", "coverage.json"), out)
    return {k: {kk: vv for kk, vv in v.items() if kk != "per_lenslet"} for k, v in out.items()}


def view_diversity(ctx: RunContext) -> list[dict[str, Any]]:
    """Pose-diversity proxies per view from its local grids (no fitted geometry)."""
    out = []
    with sqlite_db(ctx.path("observations.sqlite")) as con:
        con.row_factory = _dict_factory
        for v in con.execute("SELECT view_id FROM views").fetchall():
            grids = [
                json.loads(r["grid"])
                for r in con.execute(
                    "SELECT grid FROM tiles WHERE view_id=? AND grid != 'null'", (v["view_id"],)
                )
            ]
            if not grids:
                continue
            ei = np.array([g["e_i"] for g in grids])
            ej = np.array([g["e_j"] for g in grids])
            li, lj = np.linalg.norm(ei, axis=1), np.linalg.norm(ej, axis=1)
            out.append(
                {
                    "view_id": v["view_id"],
                    "tiles_with_grid": len(grids),
                    "spacing_px_median": float(np.median(0.5 * (li + lj))),
                    "anisotropy_median": float(np.median(np.maximum(li, lj) / np.minimum(li, lj))),
                    "axis_angle_deg_median": float(
                        np.degrees(np.median(np.arctan2(ei[:, 1], ei[:, 0])))
                    ),
                }
            )
    return out


def make_split(ctx: RunContext) -> dict[str, Any]:
    path = ctx.path("split.json")
    views = load_views(ctx)
    with sqlite_db(ctx.path("observations.sqlite")) as con:
        acc = {r[0]: r[1] for r in con.execute("SELECT view_id, accepted FROM views").fetchall()}
    groups: dict[str, dict[str, Any]] = {}
    for v in views:
        g = v.get("hold_id") or v.get("member_of") or v.get("sequence_id") or v["view_id"]
        e = groups.setdefault(g, {"session_id": v["session_id"], "views": [], "t": []})
        e["views"].append(v["view_id"])
        e["t"].append(v["t_s"])
    # merge groups of different cameras in one session that overlap in time
    parent = {g: g for g in groups}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    keys = sorted(groups)
    for a in range(len(keys)):
        for b in range(a + 1, len(keys)):
            ga, gb = groups[keys[a]], groups[keys[b]]
            if ga["session_id"] != gb["session_id"]:
                continue
            if (
                min(ga["t"]) <= max(gb["t"])
                and min(gb["t"]) <= max(ga["t"])
                and keys[a].split("/")[1] != keys[b].split("/")[1]
            ):
                parent[find(keys[a])] = find(keys[b])
    merged: dict[str, list[str]] = {}
    for g in keys:
        merged.setdefault(find(g), []).extend(groups[g]["views"])
    sessions_with_ids = sorted({v["session_id"] for v in views if acc.get(v["view_id"], 0) > 0})
    rng = np.random.default_rng(ctx.cfg.random_seed)
    fr = ctx.cfg.split_fractions
    assign: dict[str, str] = {}
    if len(sessions_with_ids) >= 3:
        unit = "session"
        order = list(rng.permutation(sessions_with_ids))
        n = len(order)
        n_test = max(1, int(round(fr["test"] * n)))
        n_tune = max(1, int(round(fr["tune"] * n)))
        sess_split = {
            s: ("test" if k < n_test else "tune" if k < n_test + n_tune else "train")
            for k, s in enumerate(order)
        }
        for _root, vids in merged.items():
            s = next(v for v in views if v["view_id"] == vids[0])["session_id"]
            for vid in vids:
                assign[vid] = sess_split.get(s, "unused_no_identities")
        independence = "whole recordings held out"
    else:
        unit = "group"
        roots = list(rng.permutation(sorted(merged)))
        n = len(roots)
        cut1, cut2 = int(fr["train"] * n), int((fr["train"] + fr["tune"]) * n)
        for k, r in enumerate(roots):
            lab = "train" if k < cut1 else "tune" if k < cut2 else "test"
            for vid in merged[r]:
                assign[vid] = lab
        independence = (
            "held-out holds/sequences WITHIN recordings: weaker than separate-"
            "session validation and must be reported as such"
        )
    doc = {
        "schema_version": 1,
        "unit": unit,
        "independence": independence,
        "seed": ctx.cfg.random_seed,
        "fractions": fr,
        "groups": len(merged),
        "assignment": assign,
        "sessions_with_identified_observations": sessions_with_ids,
        "rule": "all frames of a hold and all sensors of a moment share one split",
    }
    doc["fingerprint"] = fingerprint(doc["assignment"])
    if path.exists():
        old = read_json(path)
        if old.get("fingerprint") != doc["fingerprint"]:
            return {
                "status": "kept_existing",
                "note": "split.json exists and is immutable; the "
                "observation pool changed -- create a new split explicitly "
                "(`trilobite-calibrate split --new`) and document why",
                "existing": old.get("fingerprint"),
                "would_be": doc["fingerprint"],
            }
        return {"status": "unchanged", "fingerprint": doc["fingerprint"]}
    write_json(path, doc)
    counts = {k: sum(1 for x in assign.values() if x == k) for k in set(assign.values())}
    return {"status": "written", "unit": unit, "views": counts, "independence": independence}
