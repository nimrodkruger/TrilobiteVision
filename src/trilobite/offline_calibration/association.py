"""Stage C2: board identities for local grids (architecture section 12).

Local grid indices stay distinct from board IDs until one of these anchors
succeeds; everything else remains `unanchored`/`ambiguous` with its reason
and never enters a metric fit.

Anchors, in order:

1. **Full-extent patch.** A component whose grid extent equals the board's
   inner-corner extent (e.g. 5 x 3) has exactly one placement: its extremal
   lines are the board's outer lines. Missing interior corners are allowed.
   (A smaller extent has several placements and stays ambiguous: offsets are
   tested, not guessed.)
2. **Same-hold propagation.** A member frame of a static hold inherits IDs
   from the hold's anchored stack, corner by corner, only where the corner
   lies within `0.3 x spacing` of the stack's corner and the match is
   one-to-one. Same recording, same hold, never across recordings.
3. **Manual anchors** from a reviewed annotation file: per (view, lenslet),
   one local corner `local_ij` named as board corner `board_IJ`, plus which
   local axis (with sign) runs along board I and J, and who supplied it. The
   mapping is checked against the board extent; it is recorded as a manual
   anchor, never as detector evidence.

Orientation. A board with an even (or odd) number of squares on both axes
is 180-degree symmetric: no image reveals which printed corner is I=J=0.
Labelling differs only by the rotation of the board about its normal, which
is a rigid board-pose change and leaves the calibration unchanged -- but it
must be the *same* choice in every micro-image of a view, because all tiles
share one board pose. So each view fixes one convention: the board I axis is
the direction (mod 180 deg) of the median I axis over the view's full-extent
components, signed to have positive native u (or positive v when vertical);
J is then the 90-degree-clockwise (image, v down) direction. A component
whose axis disagrees with the view's by more than `MAX_AXIS_DEVIATION_DEG`
is marked ambiguous (micro-images of one view share orientation within a
few degrees). Because every tile signs its axis against one fixed reference
vector, a view never mixes the two 180-degree labellings.
Cross-camera shared poses would additionally need a verified common
convention; that is flagged, not assumed.
"""

# I and J are the board column/row indices throughout, as in the architecture docs.
# ruff: noqa: E741

from __future__ import annotations

import math
from typing import Any

import numpy as np

from .contracts import Observation, feature_id
from .detection import TileResult

MAX_AXIS_DEVIATION_DEG = 20.0
PROPAGATION_TOL = 0.3


def _axis_angle(v: np.ndarray) -> float:
    return math.degrees(math.atan2(v[1], v[0]))


def _fold(a: float) -> float:
    """Angle mod 180 into (-90, 90]."""
    a = (a + 90.0) % 180.0 - 90.0
    return 90.0 if a == -90.0 else a


def _circ_median_mod180(angles: list[float]) -> float:
    z = np.exp(2j * np.radians(angles))
    m = np.angle(np.median(z.real) + 1j * np.median(z.imag)) / 2
    return _fold(math.degrees(m))


def label_full_extent(tile: TileResult, board_inner: tuple[int, int]) -> dict[str, Any] | None:
    """If the grid's extent equals the board's, return the local->board mapping basis."""
    g = tile.grid
    if not g:
        return None
    nI, nJ = max(board_inner), min(board_inner)
    si = g["i_range"][1] - g["i_range"][0] + 1
    sj = g["j_range"][1] - g["j_range"][0] + 1
    if (si, sj) == (nI, nJ):
        long_axis, long_vec, short_vec = "i", np.array(g["e_i"]), np.array(g["e_j"])
    elif (si, sj) == (nJ, nI):
        long_axis, long_vec, short_vec = "j", np.array(g["e_j"]), np.array(g["e_i"])
    else:
        return None
    if nI == nJ:
        return {"square_board": True}
    return {"long_axis": long_axis, "long_vec": long_vec, "short_vec": short_vec}


def assign_view(
    view: dict[str, Any],
    tiles: list[TileResult],
    board: dict[str, Any],
    inherited: dict[str, list[tuple[float, float, str]]] | None = None,
    manual: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> tuple[list[Observation], dict[str, Any]]:
    """Board IDs for all tiles of one view. Returns observations + view summary."""
    nI, nJ = board["inner_corners"]
    px, py = board["pitch_mm"]
    full = {}
    for t in tiles:
        lab = label_full_extent(t, (nI, nJ))
        if lab and not lab.get("square_board"):
            full[t.lenslet_id] = lab
    summary: dict[str, Any] = {"full_extent_components": len(full), "convention": None}
    ref = None
    if full:
        ref = _circ_median_mod180([_axis_angle(v["long_vec"]) for v in full.values()])
        summary["convention"] = {
            "I_axis_image_angle_deg": ref,
            "rule": "I axis = median full-extent long axis (mod 180), signed toward +u "
            "(+v if vertical); J = 90 deg clockwise in the image (v down)",
            "board_symmetric_180": board.get("symmetric_180"),
        }
    obs: list[Observation] = []
    for t in tiles:
        base = {
            "view_id": view["view_id"],
            "camera_id": view["camera_id"],
            "session_id": view["session_id"],
            "lenslet_id": t.lenslet_id,
            "target_id": board["target_id"],
        }
        grid_pts = t.accepted()
        lab = full.get(t.lenslet_id)
        status, reason, mapping = "ambiguous", "", None
        if lab is not None:
            ang = _axis_angle(lab["long_vec"])
            dev = abs(_fold(ang - ref))
            if dev > MAX_AXIS_DEVIATION_DEG:
                reason = (
                    f"I axis deviates {dev:.0f} deg from this view's convention "
                    f"(micro-images of one view share orientation)"
                )
            else:
                mapping = _mapping(t, lab, ref, (nI, nJ))
                status = "accepted"
                reason = "full-extent patch; view orientation convention"
        elif t.grid and (view["view_id"], t.lenslet_id) in (manual or {}):
            mapping, why = _manual_mapping(
                manual[(view["view_id"], t.lenslet_id)], grid_pts, (nI, nJ)
            )
            if mapping is not None:
                status = "accepted"
                reason = why
            else:
                reason = why
        elif t.grid and t.lenslet_id in (inherited or {}):
            mapping = "inherited"
        elif t.grid:
            g = t.grid
            si = g["i_range"][1] - g["i_range"][0] + 1
            sj = g["j_range"][1] - g["j_range"][0] + 1
            placements = _placements(si, sj, nI, nJ)
            reason = (
                g.get("extent_conflict")
                or f"partial patch {si}x{sj}: {placements} possible board placements; "
                f"no anchor in this view"
            )
        if mapping == "inherited":
            n_ok = 0
            pts = inherited[t.lenslet_id]
            spacing = t.grid["spacing_px"]
            claimed: set[str] = set()
            for c in grid_pts:
                d = [(math.hypot(c.u - u, c.v - v), fid) for u, v, fid in pts]
                d.sort()
                if (
                    d
                    and d[0][0] < PROPAGATION_TOL * spacing
                    and (len(d) < 2 or d[1][0] > PROPAGATION_TOL * spacing)
                    and d[0][1] not in claimed
                ):
                    claimed.add(d[0][1])
                    I, J = (int(x) for x in d[0][1][1:].split("J"))
                    obs.append(
                        Observation(
                            **base,
                            feature=d[0][1],
                            u=c.u,
                            v=c.v,
                            cov=c.cov,
                            x_mm=I * px,
                            y_mm=J * py,
                            z_mm=0.0,
                            status="accepted",
                            reason="propagated from the anchored stack of this hold",
                            evidence={
                                "local_ij": [c.i, c.j],
                                "match_px": d[0][0],
                                "anchor": "hold_propagation",
                            },
                        )
                    )
                    n_ok += 1
                else:
                    obs.append(
                        Observation(
                            **base,
                            feature="",
                            u=c.u,
                            v=c.v,
                            cov=c.cov,
                            x_mm=math.nan,
                            y_mm=math.nan,
                            z_mm=math.nan,
                            status="ambiguous",
                            reason="no unique match to the hold stack's anchored corners",
                            evidence={"local_ij": [c.i, c.j]},
                        )
                    )
            t.roi_class = "identified" if n_ok else "unanchored"
            continue
        if status == "accepted" and mapping is not None:
            t.roi_class = "identified"
            for c in grid_pts:
                I, J = mapping(c.i, c.j)
                obs.append(
                    Observation(
                        **base,
                        feature=feature_id(I, J),
                        u=c.u,
                        v=c.v,
                        cov=c.cov,
                        x_mm=I * px,
                        y_mm=J * py,
                        z_mm=0.0,
                        status="accepted",
                        reason=reason,
                        evidence={
                            "local_ij": [c.i, c.j],
                            "anchor": "full_extent",
                            "convention_deg": ref,
                        },
                    )
                )
        else:
            if t.grid:
                t.roi_class = (
                    "ambiguous"
                    if lab is not None or t.grid.get("extent_conflict")
                    else "unanchored"
                )
            for c in grid_pts:
                obs.append(
                    Observation(
                        **base,
                        feature="",
                        u=c.u,
                        v=c.v,
                        cov=c.cov,
                        x_mm=math.nan,
                        y_mm=math.nan,
                        z_mm=math.nan,
                        status="ambiguous",
                        reason=reason,
                        evidence={"local_ij": [c.i, c.j]},
                    )
                )
        for c in t.candidates:
            if c.status == "rejected":
                obs.append(
                    Observation(
                        **base,
                        feature="",
                        u=c.u,
                        v=c.v,
                        cov=c.cov,
                        x_mm=math.nan,
                        y_mm=math.nan,
                        z_mm=math.nan,
                        status="rejected",
                        reason=c.reason,
                        evidence={"score": c.score, "scales": c.scales},
                    )
                )
    summary["accepted"] = sum(o.status == "accepted" for o in obs)
    summary["ambiguous"] = sum(o.status == "ambiguous" for o in obs)
    summary["rejected"] = sum(o.status == "rejected" for o in obs)
    summary["cross_camera_convention"] = "unverified: each camera's views use their own convention"
    return obs, summary


def _manual_mapping(a: dict[str, Any], pts, inner: tuple[int, int]):
    """Mapping from a reviewed manual anchor, or (None, reason) if inconsistent."""
    i0, j0 = a["local_ij"]
    I0, J0 = a["board_IJ"]
    axes = {"i": (0, 1), "-i": (0, -1), "j": (1, 1), "-j": (1, -1)}
    try:
        ia, isg = axes[a["I_along"]]
        ja, jsg = axes[a["J_along"]]
    except KeyError:
        return None, "manual anchor axis must be one of i, -i, j, -j"
    if ia == ja:
        return None, "manual anchor maps I and J onto the same local axis"
    nI, nJ = inner

    def f(i: int, j: int) -> tuple[int, int]:
        loc = (i - i0, j - j0)
        return I0 + isg * loc[ia], J0 + jsg * loc[ja]

    for c in pts:
        I, J = f(c.i, c.j)
        if not (0 <= I < nI and 0 <= J < nJ):
            return None, (
                f"manual anchor by {a.get('by', '?')} places local ({c.i},{c.j}) at "
                f"board ({I},{J}), outside the board: rejected"
            )
    return f, f"manual anchor by {a.get('by', '?')} ({a.get('note', '')})"


def _placements(si: int, sj: int, nI: int, nJ: int) -> int:
    a = max(0, nI - si + 1) * max(0, nJ - sj + 1)
    b = max(0, nI - sj + 1) * max(0, nJ - si + 1)
    return a + b


def _mapping(t: TileResult, lab: dict[str, Any], ref: float, inner: tuple[int, int]):
    """local (i, j) -> board (I, J) under the view convention."""
    nI, nJ = inner
    g = t.grid
    # One fixed reference vector per view; ref is in (-90, 90] so r points to
    # +u (or +v when exactly vertical). Every tile signs its axis against the
    # same r, so the choice is consistent across the view's micro-images.
    r = np.array([math.cos(math.radians(ref)), math.sin(math.radians(ref))])
    lv, sv = lab["long_vec"], lab["short_vec"]
    s_long = 1 if np.dot(lv, r) >= 0 else -1
    eI = s_long * lv
    jdir = np.array([-eI[1], eI[0]])  # 90 deg clockwise, v down
    s_short = 1 if np.dot(sv, jdir) >= 0 else -1
    ir, jr = g["i_range"], g["j_range"]

    def f(i: int, j: int) -> tuple[int, int]:
        a, b = (i, j) if lab["long_axis"] == "i" else (j, i)
        arange = ir if lab["long_axis"] == "i" else jr
        brange = jr if lab["long_axis"] == "i" else ir
        I = (a - arange[0]) if s_long > 0 else (arange[1] - a)
        J = (b - brange[0]) if s_short > 0 else (brange[1] - b)
        return int(I), int(J)

    return f
