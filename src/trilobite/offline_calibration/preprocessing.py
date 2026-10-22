"""Stage B4: views, preprocessing candidates and static stacks.

A **view** is what features are detected on: one frame, or one static stack
of a hold. Preprocessing candidates (config `preprocessing_candidates`):

  raw                     frame minus its scalar median bias (labelled
                          uncorrected; used when no dark exists)
  dark_only               frame minus the matched dark mean
  dark_and_static_stack   robust sigma-clipped mean of a hold's
                          dark-subtracted member frames

No row subtraction from image row means (it would move corners: the board has
real row structure), no smoothing, no frequency notching. Row effects are
measured in `radiometry` and shown in the cleaning gallery; candidate row
filters can be added later and compared on identical holds.

Stacks store mean, temporal variance, valid counts, outlier mask, member list
and a correlation-aware uncertainty: the effective sample count uses the
lag-1 temporal autocorrelation of the residuals, so mean variance is not
simply pixel variance / N. Unstacked member frames remain views of their own
(`frame`, `member_of`), so preprocessing bias can be checked by comparing
their corners with the stack's.
"""

from __future__ import annotations

import re
from typing import Any

import numpy as np

from .artifacts import read_json, write_json, write_npy
from .context import RunContext
from .quality import frame_signal
from .quality import load as load_quality
from .radiometry import load_dark

CLIP_SIGMA = 3.0


def safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s)


def robust_stack(frames: np.ndarray) -> dict[str, np.ndarray | float]:
    med = np.median(frames, axis=0)
    mad = 1.4826 * np.median(np.abs(frames - med[None]), axis=0) + 1e-3
    out = np.abs(frames - med[None]) > CLIP_SIGMA * mad[None]
    w = ~out
    cnt = w.sum(0)
    mean = np.where(cnt > 0, (frames * w).sum(0) / np.maximum(cnt, 1), med)
    var = np.where(
        cnt > 1, ((frames - mean[None]) ** 2 * w).sum(0) / np.maximum(cnt - 1, 1), np.nan
    )
    r = frames - mean[None]
    if frames.shape[0] > 2:
        num = np.nanmean(r[1:] * r[:-1])
        den = np.nanmean(r * r) + 1e-9
        rho = float(np.clip(num / den, 0.0, 0.95))
    else:
        rho = 0.0
    n = frames.shape[0]
    n_eff = max(1.0, n * (1 - rho) / (1 + rho))
    return {
        "mean": mean.astype(np.float32),
        "var": var.astype(np.float32),
        "count": cnt.astype(np.uint16),
        "outliers": out.any(0),
        "rho_lag1": rho,
        "n_eff": n_eff,
    }


def run(ctx: RunContext, heads: list[tuple[str, str]]) -> dict[str, Any]:
    seg = read_json(ctx.path("segments.json"))
    cands = ctx.cfg.preprocessing_candidates
    mode = ctx.cfg.motion_mode
    cap = ctx.cfg.max_views_per_session
    views: list[dict[str, Any]] = []
    summary: dict[str, Any] = {}
    for sid, cam in heads:
        h = seg["heads"][f"{sid}/{cam}"]
        frames = {f["seq"]: f for f in ctx.frames(sid, cam)}
        q = {r["seq"]: r for r in load_quality(ctx, sid, cam)}
        dark, ddesc = load_dark(ctx, sid, cam)
        frame_cand = "dark_only" if (dark is not None and "dark_only" in cands) else "raw"
        nv = 0
        hold_seqs = set()
        if mode in ("stationary_holds", "holds_and_frames"):
            for hold in h["holds"][:cap]:
                members = hold["seqs"]
                hold_seqs.update(members)
                if dark is not None and "dark_and_static_stack" in cands:
                    imgs = np.stack([ctx.read(frames[s]) - dark for s in members])
                    st = robust_stack(imgs)
                    base = ctx.path("stacks", safe(hold["hold_id"]))
                    for k in ("mean", "var", "count", "outliers"):
                        write_npy(base / f"{k}.npy", st[k])
                    member_noise = float(np.median([q[s]["noise"] for s in members]))
                    write_json(
                        base / "membership.json",
                        {
                            "hold_id": hold["hold_id"],
                            "members": members,
                            "rho_lag1": st["rho_lag1"],
                            "n_eff": st["n_eff"],
                            "dark": ddesc.get("kind"),
                            "member_noise_px": member_noise,
                            "stack_noise_px": member_noise / np.sqrt(st["n_eff"]),
                            "note": "noise of the mean uses n_eff from lag-1 autocorrelation",
                        },
                    )
                    views.append(
                        {
                            "view_id": f"{hold['hold_id']}/stack",
                            "session_id": sid,
                            "camera_id": cam,
                            "kind": "stack",
                            "candidate": "dark_and_static_stack",
                            "hold_id": hold["hold_id"],
                            "sequence_id": hold["sequence_id"],
                            "seqs": members,
                            "seq": members[len(members) // 2],
                            "t_s": q[members[len(members) // 2]]["t_s"],
                            "noise_px": member_noise / np.sqrt(st["n_eff"]),
                            "stack_dir": str(base.relative_to(ctx.run_dir)),
                        }
                    )
                    nv += 1
                for s in (members[0], members[len(members) // 2]):
                    views.append(
                        _frame_view(
                            sid,
                            cam,
                            s,
                            q,
                            frame_cand,
                            hold["sequence_id"],
                            member_of=hold["hold_id"],
                        )
                    )
                    nv += 1
        if mode in ("frames", "holds_and_frames"):
            sharp_ref = [q[s]["sharpness"] for s in hold_seqs] or [
                r["sharpness"] for r in q.values() if r["lit"]
            ]
            thr = 0.7 * float(np.median(sharp_ref)) if sharp_ref else 0.0
            pool = [
                s
                for s, lab in h["frame_labels"].items()
                if lab in ("stationary", "unknown", "moving")
                and int(s) not in hold_seqs
                and q[int(s)]["sharpness"] >= thr
            ]
            pool = sorted(int(s) for s in pool)
            budget = max(0, cap - nv)
            if pool and budget:
                pick = pool[:: max(1, int(np.ceil(len(pool) / budget)))]
                seq_of = {}
                for sq in h["sequences"]:
                    for s in pool:
                        if sq["first_seq"] <= s <= sq["last_seq"]:
                            seq_of[s] = sq["sequence_id"]
                for s in pick:
                    v = _frame_view(sid, cam, s, q, frame_cand, seq_of.get(s))
                    v["label"] = (
                        h["frame_labels"][str(s)]
                        if str(s) in h["frame_labels"]
                        else h["frame_labels"].get(s)
                    )
                    views.append(v)
                    nv += 1
        summary[f"{sid}/{cam}"] = {
            "views": nv,
            "frame_candidate": frame_cand,
            "dark": ddesc.get("kind") if dark is not None else "none",
        }
    write_json(ctx.path("views.json"), {"schema_version": 1, "views": views})
    return summary


def _frame_view(sid, cam, s, q, cand, sequence_id, member_of=None) -> dict[str, Any]:
    return {
        "view_id": f"{sid}/{cam}/f{int(s)}",
        "session_id": sid,
        "camera_id": cam,
        "kind": "frame",
        "candidate": cand,
        "seq": int(s),
        "seqs": [int(s)],
        "t_s": q[int(s)]["t_s"],
        "sequence_id": sequence_id,
        "member_of": member_of,
        "noise_px": q[int(s)]["noise"],
    }


def view_image(ctx: RunContext, view: dict[str, Any]) -> np.ndarray:
    """The preprocessed float32 image a view's features are measured on."""
    if view["kind"] == "stack":
        return np.load(ctx.path(view["stack_dir"], "mean.npy"))
    img = ctx.read(ctx.frame(view["session_id"], view["camera_id"], view["seq"]))
    if view["candidate"] == "dark_only":
        dark, _ = load_dark(ctx, view["session_id"], view["camera_id"])
        return img - dark
    return img - frame_signal(img)["bias"]


def load_views(ctx: RunContext) -> list[dict[str, Any]]:
    return read_json(ctx.path("views.json"))["views"]
