"""Stage B1: per-frame quality measurements, streamed (architecture 6B).

Measured per admitted frame, on stable regions, without loading a recording:

* bias       median of the frame (most pixels are inter-lenslet dark)
* noise      robust pixel noise from horizontal differences (MAD), which a
             row offset cancels out of -- so banding does not inflate it
* row_noise  robust spread of per-row medians of the out-of-ROI pixels: the
             banding amplitude, measured where the scene is not
* signal     p99.5 inside the ROI union minus bias, in noise units
* clipping   fraction of ROI pixels at or above the recorded saturation level
* sharpness  mean squared Laplacian inside illuminated ROI pixels, per signal^2
* motion     frame-to-frame translation (px) of the target texture inside
             the brightest micro-images: each tile is cross-correlated with
             the same tile of the previous frame over +-`MAX_TILE_SHIFT` px
             (a global correlation aliases by whole lenslet pitches, because
             every micro-image shows nearly the same pattern). Reported as the
             median tile shift and the median normalised correlation at that
             shift; a content change (entry, exit, rotation, blur) lowers the
             correlation. Never measured across a recorded gap above
             `max_gap_s`. Gap rows steady this estimate only; they never
             correct pixels used for geometry.

Cheap screening uses `downsample`; nothing here touches geometry.
"""

from __future__ import annotations

from typing import Any

import numpy as np
from scipy import ndimage as ndi

from .artifacts import build_sqlite, sqlite_db
from .context import RunContext, _dict_factory
from .inventory import seq_times

SCHEMA = """
CREATE TABLE quality (session_id TEXT, camera_id TEXT, seq INTEGER, t_s REAL,
  bias REAL, noise REAL, row_noise REAL, signal_p995 REAL, signal_snr REAL,
  clip_fraction REAL, sharpness REAL, shift_u REAL, shift_v REAL, shift_px REAL,
  corr_peak REAL, gap_before_s REAL, lit INTEGER, PRIMARY KEY (session_id, camera_id, seq));
"""

SATURATION = 65000


def pixel_noise(img: np.ndarray) -> float:
    d = np.diff(img[::2, ::2], axis=1).ravel()
    return float(1.4826 * np.median(np.abs(d - np.median(d))) / np.sqrt(2.0)) + 1e-6


def frame_signal(img: np.ndarray, roi: np.ndarray | None = None) -> dict[str, float]:
    bias = float(np.median(img))
    noise = pixel_noise(img)
    region = img[roi] if roi is not None and roi.any() else img
    p = float(np.percentile(region, 99.5))
    return {"bias": bias, "noise": noise, "signal_p995": p - bias, "signal_snr": (p - bias) / noise}


MAX_TILE_SHIFT = 10
MOTION_TILES = 24


def tile_shift(
    a: np.ndarray,
    b: np.ndarray,
    max_shift: int = MAX_TILE_SHIFT,
) -> tuple[float, float, float]:
    """Shift (du, dv) of tile b relative to tile a, and the normalised correlation there.

    The centre of `a` (inset by max_shift) is matched in `b` with normalised
    cross-correlation over integer shifts within +-max_shift, refined by a
    3-point parabola. A best match on the search border is reported at the
    border with its (low-confidence) correlation, never extrapolated.
    """
    import cv2

    m = int(max_shift)
    tpl = np.ascontiguousarray(a[m:-m, m:-m], np.float32)
    if tpl.size == 0 or float(tpl.std()) == 0.0 or float(b.std()) == 0.0:
        return 0.0, 0.0, -1.0
    grid = cv2.matchTemplate(np.ascontiguousarray(b, np.float32), tpl, cv2.TM_CCOEFF_NORMED)
    j, i = np.unravel_index(int(np.argmax(grid)), grid.shape)
    r0 = float(grid[j, i])

    def para(lo: float, c: float, hi: float) -> float:
        d = lo - 2 * c + hi
        return 0.0 if d >= 0 else float(np.clip(0.5 * (lo - hi) / d, -0.5, 0.5))

    fu = para(grid[j, i - 1], r0, grid[j, i + 1]) if 0 < i < grid.shape[1] - 1 else 0.0
    fv = para(grid[j - 1, i], r0, grid[j + 1, i]) if 0 < j < grid.shape[0] - 1 else 0.0
    return i - m + fu, j - m + fv, r0


def row_medians(img: np.ndarray, mask: np.ndarray, fill: float) -> np.ndarray:
    """Per-row median over masked pixels (vectorised); `fill` for empty rows."""
    with np.errstate(all="ignore"):
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            m = np.nanmedian(np.where(mask, img.astype(np.float32), np.nan), axis=1)
    return np.where(np.isfinite(m), m, fill).astype(np.float32)


def motion_tiles(boxes: list, mean_img: np.ndarray, n: int = MOTION_TILES) -> list:
    """The n boxes with the most illuminated signal, for motion measurement."""
    scored = sorted(boxes, key=lambda b: -float(mean_img[b.v0 : b.v1, b.u0 : b.u1].mean()))
    return scored[:n]


def frame_motion(prev: list[np.ndarray], cur: list[np.ndarray]) -> tuple[float, float, float]:
    """Median tile shift (du, dv) and median tile correlation between two frames' tile crops."""
    r = np.array([tile_shift(a, b) for a, b in zip(prev, cur, strict=True)])
    return float(np.median(r[:, 0])), float(np.median(r[:, 1])), float(np.median(r[:, 2]))


def motion_crops(
    img: np.ndarray,
    bias: float,
    gap_sub: np.ndarray,
    envelope: np.ndarray,
    weight: np.ndarray,
    tiles: list,
    tile_sigma: float = 12.0,
) -> list[np.ndarray]:
    """Content crops for motion estimation only, one per motion tile.

    Static structure must not dominate the correlation, or every estimate
    locks to zero shift: hot pixels are median-suppressed, the per-row median
    of the inter-lenslet gap pixels removes banding, vignetting is divided
    out, and each crop's local mean is removed so only moving target texture
    remains.
    """
    rm = row_medians(img[:, ::4], gap_sub, bias)
    out = []
    for b in tiles:
        c = img[b.v0 : b.v1, b.u0 : b.u1].astype(np.float32)
        c = ndi.median_filter(c, size=3)
        c = (c - rm[b.v0 : b.v1, None]) / envelope[b.v0 : b.v1, b.u0 : b.u1]
        wt = weight[b.v0 : b.v1, b.u0 : b.u1]
        local = ndi.gaussian_filter(c * wt, tile_sigma) / (
            ndi.gaussian_filter(wt, tile_sigma) + 1e-6
        )
        out.append(((c - local) * wt).astype(np.float32))
    return out


def motion_weight(valid: np.ndarray) -> np.ndarray:
    """Soft weight inside illuminated ROI pixels; hard edges would correlate at zero shift."""
    return ndi.gaussian_filter(valid.astype(np.float32), 4.0)


def is_lit(sig: dict[str, float], snr_min: float = 25.0) -> bool:
    return sig["signal_snr"] >= snr_min


def run(
    ctx: RunContext,
    roi_masks: dict[tuple[str, str], dict[str, np.ndarray]],
    roi_boxes: dict[tuple[str, str], list],
) -> dict[str, Any]:
    q = ctx.cfg.quality
    ds = max(1, int(q.downsample))
    rows = []
    summary: dict[str, Any] = {}
    keys = sorted(roi_masks)
    for k, (sid, cam) in enumerate(keys):
        masks = roi_masks[(sid, cam)]
        valid = masks["valid"][::ds, ::ds]
        outside = ~masks["roi"][::ds, ::ds]
        env = ndi.gaussian_filter(masks["mean"].astype(np.float32), 8)
        env = np.maximum(env, 0.2 * float(env.max()) + 1e-3)
        mweight = motion_weight(masks["valid"])
        tiles = motion_tiles(roi_boxes[(sid, cam)], masks["mean"])
        gap_sub = ~masks["roi"][:, ::4]
        frames = ctx.frames(sid, cam)
        t = seq_times(frames)
        prev = None
        prev_t = None
        lit_n = 0
        for n, f in enumerate(frames):
            if n % 50 == 0:
                ctx.progress.emit("quality", n, len(frames), f"frames {sid}/{cam}")
            img = ctx.read(f)
            small = img[::ds, ::ds]
            sig = frame_signal(img, masks["roi"])
            lit = is_lit(sig)
            lit_n += int(lit)
            clip = float(np.mean(img[masks["roi"]] >= SATURATION)) if masks["roi"].any() else 0.0
            # banding: per-row medians outside the ROIs
            out_rows = np.where(outside.any(1))[0]
            rm = (
                row_medians(small, outside, sig["bias"])[out_rows] if out_rows.size else np.zeros(1)
            )
            row_noise = float(1.4826 * np.median(np.abs(rm - np.median(rm))))
            lap = ndi.laplace(small - sig["bias"])
            sharp = (
                float(np.mean(lap[valid] ** 2) / max(sig["signal_p995"], 1.0) ** 2)
                if valid.any()
                else 0.0
            )
            gap = None if prev_t is None else float(t[n] - prev_t)
            cur = motion_crops(img, sig["bias"], gap_sub, env, mweight, tiles) if lit else None
            du = dv = mag = peak = None
            if prev is not None and cur is not None and gap is not None and gap <= q.max_gap_s:
                du, dv, peak = frame_motion(prev, cur)
                mag = float(np.hypot(du, dv))
            prev, prev_t = cur, t[n]
            rows.append(
                (
                    sid,
                    cam,
                    int(f["seq"]),
                    float(t[n]),
                    sig["bias"],
                    sig["noise"],
                    row_noise,
                    sig["signal_p995"],
                    sig["signal_snr"],
                    clip,
                    sharp,
                    du,
                    dv,
                    mag,
                    peak,
                    gap,
                    int(lit),
                )
            )
        summary[f"{sid}/{cam}"] = {"frames": len(frames), "lit_frames": lit_n}
        ctx.progress.emit("quality", k + 1, len(keys), "heads")
    build_sqlite(ctx.path("quality.sqlite"), SCHEMA, {"quality": rows})
    return summary


def load(ctx: RunContext, sid: str, cam: str) -> list[dict[str, Any]]:
    with sqlite_db(ctx.path("quality.sqlite")) as con:
        con.row_factory = _dict_factory
        return con.execute(
            "SELECT * FROM quality WHERE session_id=? AND camera_id=? ORDER BY seq", (sid, cam)
        ).fetchall()
