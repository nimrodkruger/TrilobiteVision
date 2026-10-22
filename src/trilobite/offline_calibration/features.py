"""Stage C: run detection and association over every view; write observations.sqlite.

Stacks are processed before their member frames so a member frame can
inherit identities from its own hold's anchored stack (same recording, same
hold). Without a confirmed target definition the stage still detects and
assembles local grids, but every corner stays unanchored: no metric
coordinates exist without measured board geometry.
"""

from __future__ import annotations

import json
import math
from typing import Any

from .artifacts import build_sqlite
from .association import assign_view
from .context import RunContext
from .contracts import Observation
from .detection import detect_view
from .preprocessing import load_views, view_image
from .rois import load_masks, load_roi

SCHEMA = """
CREATE TABLE views (view_id TEXT PRIMARY KEY, session_id TEXT, camera_id TEXT, kind TEXT,
  candidate TEXT, seq INTEGER, t_s REAL, hold_id TEXT, member_of TEXT, sequence_id TEXT,
  noise_px REAL, accepted INTEGER, ambiguous INTEGER, rejected INTEGER, convention TEXT,
  identified_tiles INTEGER);
CREATE TABLE tiles (view_id TEXT, lenslet_id TEXT, roi_class TEXT, reason TEXT, snr REAL,
  aperture_fraction REAL, grid TEXT, PRIMARY KEY (view_id, lenslet_id));
CREATE TABLE observations (obs_id INTEGER PRIMARY KEY, view_id TEXT, session_id TEXT,
  camera_id TEXT, lenslet_id TEXT, target_id TEXT, feature TEXT, u REAL, v REAL,
  cuu REAL, cuv REAL, cvv REAL, cov_available INTEGER, x_mm REAL, y_mm REAL, z_mm REAL,
  status TEXT, reason TEXT, evidence TEXT);
CREATE INDEX obs_view ON observations (view_id, status);
CREATE INDEX obs_head ON observations (session_id, camera_id, lenslet_id, status);
"""


def run(
    ctx: RunContext,
    heads: list[tuple[str, str]],
    board: dict[str, Any] | None,
) -> dict[str, Any]:
    spec = ctx.cfg.detection
    views = [v for v in load_views(ctx) if (v["session_id"], v["camera_id"]) in set(heads)]
    views.sort(key=lambda v: (v["session_id"], v["camera_id"], v["kind"] != "stack", v["seq"]))
    inner = tuple(board["inner_corners"]) if board else None
    roi_cache: dict[tuple[str, str], Any] = {}
    view_rows, tile_rows, obs_rows = [], [], []
    hold_anchor: dict[str, dict[str, list[tuple[float, float, str]]]] = {}
    manual = load_manual_anchors(ctx)
    totals = {"accepted": 0, "ambiguous": 0, "rejected": 0}
    classes: dict[str, int] = {}
    for n, v in enumerate(views):
        if n % 10 == 0:
            ctx.progress.emit("features", n, len(views), "views")
        key = (v["session_id"], v["camera_id"])
        if key not in roi_cache:
            roi_cache[key] = (load_roi(ctx, *key)["boxes_obj"], load_masks(ctx, *key)["valid"])
        boxes, valid = roi_cache[key]
        img = view_image(ctx, v)
        tiles = detect_view(img, boxes, valid, float(v["noise_px"]), spec, inner)
        if board is not None:
            inherited = hold_anchor.get(v.get("member_of") or "")
            obs, summ = assign_view(v, tiles, board, inherited, manual)
        else:
            obs, summ = (
                _unanchored(v, tiles),
                {"convention": None, "note": "no confirmed target geometry"},
            )
        if v["kind"] == "stack" and v.get("hold_id"):
            per = {}
            for o in obs:
                if o.status == "accepted":
                    per.setdefault(o.lenslet_id, []).append((o.u, o.v, o.feature))
            hold_anchor[v["hold_id"]] = per
        acc = sum(o.status == "accepted" for o in obs)
        amb = sum(o.status == "ambiguous" for o in obs)
        rej = sum(o.status == "rejected" for o in obs)
        totals["accepted"] += acc
        totals["ambiguous"] += amb
        totals["rejected"] += rej
        view_rows.append(
            (
                v["view_id"],
                v["session_id"],
                v["camera_id"],
                v["kind"],
                v["candidate"],
                v["seq"],
                v["t_s"],
                v.get("hold_id"),
                v.get("member_of"),
                v.get("sequence_id"),
                float(v["noise_px"]),
                acc,
                amb,
                rej,
                json.dumps(summ.get("convention")),
                sum(t.roi_class == "identified" for t in tiles),
            )
        )
        for t in tiles:
            classes[t.roi_class] = classes.get(t.roi_class, 0) + 1
            tile_rows.append(
                (
                    v["view_id"],
                    t.lenslet_id,
                    t.roi_class,
                    t.reason,
                    t.snr,
                    t.aperture_fraction,
                    json.dumps(t.grid),
                )
            )
        for o in obs:
            obs_rows.append(_obs_row(len(obs_rows), o))
    build_sqlite(
        ctx.path("observations.sqlite"),
        SCHEMA,
        {"views": view_rows, "tiles": tile_rows, "observations": obs_rows},
    )
    return {
        "views": len(views),
        **totals,
        "roi_classes": classes,
        "target": board["target_id"] if board else None,
        "metric_identities": board is not None,
    }


def load_manual_anchors(ctx: RunContext) -> dict[tuple[str, str], dict[str, Any]]:
    p = ctx.dataset.resolve(ctx.cfg.manual_anchors)
    if p is None or not p.exists():
        return {}
    from .artifacts import read_json

    out = {}
    for a in read_json(p).get("anchors", []):
        if not a.get("by"):
            raise ValueError(f"manual anchor {a} lacks 'by' (who supplied it)")
        out[(a["view_id"], a["lenslet_id"])] = a
    return out


def _obs_row(k: int, o: Observation) -> tuple:
    c = o.cov
    return (
        k,
        o.view_id,
        o.session_id,
        o.camera_id,
        o.lenslet_id,
        o.target_id,
        o.feature,
        o.u,
        o.v,
        c[0] if c else None,
        c[1] if c else None,
        c[2] if c else None,
        int(c is not None),
        None if math.isnan(o.x_mm) else o.x_mm,
        None if math.isnan(o.y_mm) else o.y_mm,
        None if math.isnan(o.z_mm) else o.z_mm,
        o.status,
        o.reason,
        json.dumps(o.evidence, default=float),
    )


def _unanchored(v: dict[str, Any], tiles) -> list[Observation]:
    out = []
    for t in tiles:
        for c in t.candidates:
            out.append(
                Observation(
                    v["view_id"],
                    v["camera_id"],
                    v["session_id"],
                    t.lenslet_id,
                    "",
                    "",
                    c.u,
                    c.v,
                    c.cov,
                    math.nan,
                    math.nan,
                    math.nan,
                    "ambiguous" if c.status == "grid" else "rejected",
                    "no confirmed target geometry: board identity unavailable"
                    if c.status == "grid"
                    else c.reason,
                    {"local_ij": [c.i, c.j]},
                )
            )
    return out
