"""Stage B3: dark/flat references and noise statistics (strategy section 7).

Reference policy, recorded in every descriptor:

* A `dark`-role recording in the same calibration group is preferred.
* Otherwise (the pilot) a **provisional in-recording dark** is built from
  that head's own unlit frames (`dark` label in segments). These are not
  capped darks: stray light or a dim scene can leak in, exposure/gain are not
  recorded, so the descriptor says exactly that and the reference is marked
  `provisional_in_recording`.
* No flat recordings exist in the pilot: flat-field correction is reported
  unavailable rather than approximated.

Noise model measured on the dark stack, following
`I_t = signal + dark + row_t(y) + residual`:
  fixed pattern  : dark mean image and its per-row profile
  temporal rows  : per-frame row medians minus their temporal mean -> std
  residual pixel : temporal std after removing the per-frame row offset
  hot pixels     : dark mean above median + 8 robust sigma
  gap darkness   : out-of-ROI pixels in lit frames versus the dark level,
                   i.e. whether inter-lenslet gaps are usable dark references
"""

from __future__ import annotations

from typing import Any

import numpy as np

from .artifacts import read_json, write_json, write_npy
from .context import RunContext
from .rois import load_masks

MAX_DARK_FRAMES = 64


def run(ctx: RunContext, heads: list[tuple[str, str]]) -> dict[str, Any]:
    seg = read_json(ctx.path("segments.json"))
    roles = {s.id: s.role for s in ctx.dataset.m.sessions}
    groups = {s.id: s.calibration_group for s in ctx.dataset.m.sessions}
    dark_sessions = [s for s in roles if roles[s] == "dark"]
    summary: dict[str, Any] = {}
    for sid, cam in heads:
        out = ctx.path("references", sid, cam)
        labels = seg["heads"][f"{sid}/{cam}"]["frame_labels"]
        frames = {f["seq"]: f for f in ctx.frames(sid, cam)}
        src = [d for d in dark_sessions if groups[d] == groups[sid]]
        if src:
            dark_frames = ctx.frames(src[0], cam)
            policy = f"dark recording {src[0]} in calibration group {groups[sid]}"
            kind = "dark_recording"
        else:
            dark_frames = [frames[int(s)] for s, lab in labels.items() if lab == "dark"]
            policy = (
                "provisional in-recording dark: this head's own unlit frames. Not capped "
                "darks (stray light possible); exposure/gain unrecorded."
            )
            kind = "provisional_in_recording"
        if len(dark_frames) < 8:
            desc = {
                "status": "unavailable",
                "kind": kind,
                "policy": policy,
                "dark_frames": len(dark_frames),
                "consequence": "dark-corrected candidates unavailable for this head; "
                "only the labelled 'raw' bias-subtracted experiment runs",
            }
            write_json(out / "descriptor.json", desc)
            summary[f"{sid}/{cam}"] = desc
            continue
        step = max(1, len(dark_frames) // MAX_DARK_FRAMES)
        used = dark_frames[::step][:MAX_DARK_FRAMES]
        stack = np.stack([ctx.read(f) for f in used]).astype(np.float32)
        dark_mean = np.median(stack, axis=0)
        rows_t = np.median(stack, axis=2)  # [n, H]
        row_offsets = rows_t - rows_t.mean(0, keepdims=True)
        temporal_row_std = float(np.std(row_offsets))
        resid = stack - dark_mean[None] - row_offsets[:, :, None]
        pix_std = np.std(resid, axis=0)
        fixed_rows = np.median(dark_mean, axis=1)
        med = float(np.median(dark_mean))
        # Hot pixels relative to their own row: the fixed row pattern is
        # banding, not hot pixels.
        flat = dark_mean - fixed_rows[:, None]
        mad = float(1.4826 * np.median(np.abs(flat - np.median(flat))))
        hot = flat > np.median(flat) + 8 * max(mad, 1e-3)
        masks = load_masks(ctx, sid, cam)
        lit = [
            frames[int(s)]
            for s, lab in labels.items()
            if lab in ("stationary", "unknown", "moving")
        ][::10][:20]
        gap_excess = None
        if lit:
            gap = ~masks["roi"]
            ex = [float(np.median((ctx.read(f) - dark_mean)[gap])) for f in lit]
            gap_excess = {
                "median_counts": float(np.median(ex)),
                "relative_to_temporal_row_std": float(np.median(ex)) / max(temporal_row_std, 1e-6),
                "frames": len(ex),
            }
        write_npy(out / "dark_mean.npy", dark_mean.astype(np.float32))
        write_npy(out / "dark_pixel_std.npy", pix_std.astype(np.float32))
        write_npy(out / "hot_pixels.npy", hot)
        write_npy(out / "row_offsets.npy", row_offsets.astype(np.float32))
        desc = {
            "status": "available",
            "kind": kind,
            "policy": policy,
            "dark_frames": len(used),
            "dark_seqs": [int(f["seq"]) for f in used],
            "bias_median": med,
            "fixed_row_profile_std": float(np.std(fixed_rows)),
            "temporal_row_std": temporal_row_std,
            "residual_pixel_std_median": float(np.median(pix_std)),
            "hot_pixels": int(hot.sum()),
            "gap_pixels_in_lit_frames": gap_excess,
            "gap_reference_note": "inter-lenslet gaps are a usable dark reference only if "
            "their excess over dark stays within temporal row noise",
            "flat": "unavailable: no flat-field recording in this dataset",
            "exposure_gain": None,
        }
        write_json(out / "descriptor.json", desc)
        summary[f"{sid}/{cam}"] = {
            k: desc[k]
            for k in (
                "kind",
                "dark_frames",
                "temporal_row_std",
                "residual_pixel_std_median",
                "hot_pixels",
            )
        }
    return summary


def load_dark(ctx: RunContext, sid: str, cam: str) -> tuple[np.ndarray | None, dict[str, Any]]:
    base = ctx.path("references", sid, cam)
    desc = read_json(base / "descriptor.json")
    if desc.get("status") != "available":
        return None, desc
    return np.load(base / "dark_mean.npy"), desc
