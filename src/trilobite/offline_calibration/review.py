"""Supervised visual checkpoints: portable HTML galleries and versioned decisions.

Checkpoints delivered here (architecture section 7):

  source_roi      native left/right frames, exact retained boxes, lenslet IDs,
                  coordinate axes, excluded regions shaded, ownership
                  rejections, the rejected still-sidecar candidate, and
                  representative frames from early/mid/late in each recording
  cleaning_holds  linked-scale raw / dark-corrected / stacked crops, a
                  difference image with its own labelled scale, row profiles,
                  stack variance, and the motion/hold timeline
  features        clickable patch atlas per view (native crops, corners by
                  status, board IDs or local indices, covariance ellipses,
                  rejection reasons), coverage maps, and the board diagram

Images are written once; overlays are SVG drawn in the page from embedded
JSON, so status filters, selectors and click-to-inspect work offline with no
server. All contrast is display-only and labelled; raw and corrected crops
share one scale so contrast cannot masquerade as cleaning.

A decision (`approve` / `reject` / `annotate`) records reviewer, time, notes
and the fingerprints of every artifact the checkpoint showed. It is stale as
soon as any of those fingerprints change; approval authorises continuation
for the inspected artifacts only and never overrides numerical gates.
"""

# Embedded CSS/JS for the offline galleries is kept on long lines on purpose.
# ruff: noqa: E501

from __future__ import annotations

import html
import json
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .artifacts import load_stage, read_json, sqlite_db, write_bytes, write_json
from .context import RunContext, _dict_factory
from .preprocessing import load_views, safe, view_image
from .quality import load as load_quality
from .radiometry import load_dark
from .rois import load_masks, load_roi

CHECKPOINTS = {
    "source_roi": {"stages": ["inventory", "rois"], "holds": "final ROI-restricted observations"},
    "cleaning_holds": {
        "stages": ["quality", "segments", "radiometry", "preprocess"],
        "holds": "final feature extraction",
    },
    "features": {"stages": ["features", "coverage"], "holds": "fitting"},
}

ATLAS_SCALE = 3
MAX_ATLAS_VIEWS = 4


# ---------------------------------------------------------------------------
# decisions
# ---------------------------------------------------------------------------


def checkpoint_fingerprints(ctx: RunContext, checkpoint: str) -> dict[str, str | None]:
    out = {}
    for st in CHECKPOINTS[checkpoint]["stages"]:
        rec = load_stage(ctx.run_dir, st)
        out[st] = rec["fingerprint"] if rec else None
    return out


def decision_path(ctx: RunContext, checkpoint: str) -> Path:
    return ctx.path("reviews", f"{checkpoint}.decision.json")


def decide(
    ctx: RunContext,
    checkpoint: str,
    decision: str,
    reviewer: str,
    notes: str = "",
) -> dict[str, Any]:
    if checkpoint not in CHECKPOINTS:
        raise ValueError(f"unknown checkpoint {checkpoint!r}; one of {sorted(CHECKPOINTS)}")
    fps = checkpoint_fingerprints(ctx, checkpoint)
    if any(v is None for v in fps.values()):
        raise ValueError(f"checkpoint {checkpoint} has stages that have not run: {fps}")
    if not ctx.path("reviews", checkpoint, "index.html").exists():
        raise ValueError(
            f"no gallery for {checkpoint}; run `review` first so there is something to inspect"
        )
    path = decision_path(ctx, checkpoint)
    history = read_json(path).get("history", []) if path.exists() else []
    rec = {
        "checkpoint": checkpoint,
        "decision": decision,
        "reviewer": reviewer,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "notes": notes,
        "fingerprints": fps,
        "batch_generated": False,
        "scope": f"authorises continuation past this checkpoint for exactly these "
        f"artifacts (held: {CHECKPOINTS[checkpoint]['holds']}); does not override "
        f"numerical acceptance gates",
    }
    history.append(rec)
    write_json(path, {**rec, "history": history})
    return rec


def decision_state(ctx: RunContext, checkpoint: str) -> dict[str, Any]:
    path = decision_path(ctx, checkpoint)
    fps = checkpoint_fingerprints(ctx, checkpoint)
    if not path.exists():
        return {"checkpoint": checkpoint, "state": "pending", "fingerprints": fps}
    d = read_json(path)
    stale = d.get("fingerprints") != fps
    return {
        "checkpoint": checkpoint,
        "state": "stale" if stale else d["decision"],
        "reviewer": d.get("reviewer"),
        "at": d.get("at"),
        "notes": d.get("notes"),
        "fingerprints": fps,
        "stale_reason": "upstream artifacts changed since the decision" if stale else None,
    }


# ---------------------------------------------------------------------------
# image helpers
# ---------------------------------------------------------------------------


def stretch(img: np.ndarray, lo: float, hi: float) -> np.ndarray:
    return np.clip((img.astype(np.float32) - lo) / max(hi - lo, 1e-6) * 255, 0, 255).astype(
        np.uint8
    )


def png(path: Path, img: np.ndarray) -> str:
    ok, buf = cv2.imencode(".png", img, [cv2.IMWRITE_PNG_COMPRESSION, 6])
    assert ok
    write_bytes(path, buf.tobytes())
    return path.name


def shade_excluded(gray: np.ndarray, roi: np.ndarray) -> np.ndarray:
    """BGR copy with excluded (outside-ROI) pixels tinted and hatched, never just dark."""
    bgr = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR).astype(np.float32)
    ex = ~roi
    tint = np.array([90, 40, 140], np.float32)
    bgr[ex] = 0.55 * bgr[ex] + 0.45 * tint
    yy, xx = np.mgrid[0 : gray.shape[0], 0 : gray.shape[1]]
    hatch = ((xx + yy) % 24 == 0) & ex
    bgr[hatch] = (160, 110, 200)
    return bgr.astype(np.uint8)


_CSS = """
:root{--bg:#fbfaf7;--fg:#1f1e1d;--mut:#6b6a66;--line:#d8d6cf;--card:#ffffff;
--ok:#1d9e75;--amb:#ba7517;--rej:#d33;--acc:#185fa5}
@media (prefers-color-scheme:dark){:root{--bg:#1c1b19;--fg:#ecebe6;--mut:#a3a199;--line:#3a3935;
--card:#262522}}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,sans-serif}
header{padding:14px 18px;border-bottom:1px solid var(--line)}
h1{font-size:20px;margin:0 0 4px;font-weight:600}h2{font-size:16px;margin:18px 0 8px}
.mut{color:var(--mut)}.wrap{padding:0 18px 40px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;margin:12px 0}
.row{display:flex;gap:12px;flex-wrap:wrap}.row>div{flex:1 1 420px;min-width:0}
img.zoom{max-width:100%;cursor:zoom-in;image-rendering:pixelated;border:1px solid var(--line)}
img.zoom.full{max-width:none;cursor:zoom-out}.scroll{overflow:auto;max-height:80vh}
table{border-collapse:collapse;font-size:12px;width:100%}td,th{border-bottom:1px solid var(--line);
padding:3px 6px;text-align:left;vertical-align:top}
.pill{display:inline-block;padding:1px 8px;border-radius:9px;font-size:12px;border:1px solid var(--line)}
.warn{color:var(--amb)}.bad{color:var(--rej)}.good{color:var(--ok)}
select,label{font-size:13px;margin-right:10px}code{font-size:12px}
.atlas{position:relative;display:inline-block}.atlas svg{position:absolute;left:0;top:0}
#detail canvas{image-rendering:pixelated;border:1px solid var(--line)}
"""

_ZOOM_JS = """
document.querySelectorAll('img.zoom').forEach(i=>i.addEventListener('click',()=>i.classList.toggle('full')));
"""


def page(title: str, subtitle: str, body: str, extra_js: str = "") -> bytes:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>{_CSS}</style></head><body><header><h1>{html.escape(title)}</h1>
<div class="mut">{subtitle}</div></header><div class="wrap">{body}</div>
<script>{_ZOOM_JS}{extra_js}</script></body></html>""".encode()


def _decision_banner(ctx: RunContext, checkpoint: str) -> str:
    st = decision_state(ctx, checkpoint)
    cls = {"approved": "good", "rejected": "bad", "stale": "warn"}.get(st["state"], "warn")
    cmd = (
        f"python -m trilobite.offline_calibration approve {ctx.run_dir} --checkpoint "
        f'{checkpoint} --reviewer NAME --notes "..."'
    )
    held = CHECKPOINTS[checkpoint]["holds"]
    return (
        f'<div class="card"><b>Decision:</b> <span class="{cls}">{st["state"]}</span>'
        f' &nbsp; <span class="mut">holds: {held}. Record a decision with '
        f"<code>{html.escape(cmd)}</code> (or <code>reject</code>). Development pilot: "
        f"approval reviews usefulness as development input only; it never establishes that "
        f"substituted metadata is historically correct.</span></div>"
    )


def _prov_table(rows: list[tuple[str, Any]]) -> str:
    out = "".join(
        f"<tr><th>{html.escape(str(k))}</th><td>{html.escape(str(v))}</td></tr>" for k, v in rows
    )
    return f"<table>{out}</table>"


# ---------------------------------------------------------------------------
# source_roi
# ---------------------------------------------------------------------------


def _roi_overlay_svg(
    boxes: list[dict], rejected_boxes: list[dict] | None, W: int, H: int, cls: str = "roi"
) -> str:
    parts = [
        f'<svg viewBox="0 0 {W} {H}" width="100%" style="position:absolute;left:0;top:0" '
        f'class="{cls}">'
    ]
    for b in boxes:
        parts.append(
            f'<rect x="{b["u0"] - 0.5}" y="{b["v0"] - 0.5}" width="{b["u1"] - b["u0"]}" '
            f'height="{b["v1"] - b["v0"]}" fill="none" stroke="#2fd08f" stroke-width="1.5">'
            f"<title>{b['lenslet_id']}  [{b['u0']},{b['u1']}) x [{b['v0']},{b['v1']})"
            f"</title></rect>"
        )
        parts.append(
            f'<text x="{b["u0"] + 2}" y="{b["v0"] + 11}" font-size="10" fill="#9ff">'
            f"{b['lenslet_id'][1:]}</text>"
        )
    for b in rejected_boxes or []:
        parts.append(
            f'<rect x="{b["u0"] - 0.5}" y="{b["v0"] - 0.5}" width="{b["u1"] - b["u0"]}" '
            f'height="{b["v1"] - b["v0"]}" fill="none" stroke="#ffa630" '
            f'stroke-dasharray="4 3" stroke-width="1.2" class="rejcand"/>'
        )
    parts.append(
        '<g stroke="#ff4d4d" stroke-width="3" fill="#ff4d4d"><line x1="6" y1="6" x2="120" '
        'y2="6"/><line x1="6" y1="6" x2="6" y2="120"/></g><text x="124" y="12" '
        'fill="#ff4d4d" font-size="16">+u</text><text x="10" y="138" fill="#ff4d4d" '
        'font-size="16">+v  (native sensor, origin top-left pixel centre)</text></svg>'
    )
    return "".join(parts)


def gallery_source_roi(ctx: RunContext, heads: list[tuple[str, str]]) -> Path:
    out = ctx.path("reviews", "source_roi")
    img_dir = out / "img"
    sessions = sorted({s for s, _ in heads} | {r[0] for r in _all_heads(ctx)})
    body = [_decision_banner(ctx, "source_roi")]
    inv = load_stage(ctx.run_dir, "inventory")
    if inv:
        s = inv["summary"]
        body.append(
            '<div class="card"><h2>Inventory</h2>'
            + _prov_table(
                [
                    ("recordings admitted", f"{s['recordings_admitted']} of {s['recordings']}"),
                    (
                        "rejected recordings",
                        "; ".join(
                            f"{r['session']}: {r['reason']}" for r in s["recordings_rejected"]
                        )
                        or "none",
                    ),
                    ("frames admitted", f"{s['frames_admitted']} of {s['frames_indexed']} indexed"),
                    ("salvaged chunks", s["salvaged_chunks"]),
                    ("warnings", " | ".join(s["warnings"])),
                ]
            )
            + "</div>"
        )
    body.append(
        '<div class="card"><label><input type="checkbox" id="showroi" checked> boxes '
        '+ lenslet IDs</label><label><input type="checkbox" id="showrej" checked> rejected '
        'still-sidecar candidate (dashed orange)</label><span class="mut">Click an image '
        "for 1:1 native pixels. Excluded (outside-ROI) pixels are tinted violet and "
        "hatched. Display contrast: linear p1-p99.7 per image, display only.</span></div>"
    )
    for sid in sessions:
        body.append(f"<h2>{html.escape(sid)}</h2><div class='row'>")
        for cam in ("left", "right"):
            body.append("<div class='card'>")
            body.append(f"<b>{cam}</b><br>")
            roi = load_roi(ctx, sid, cam) if (sid, cam) in heads else None
            rj = ctx.path("lattice", sid, cam, "roi.json")
            if roi is None:
                msg = (
                    read_json(rj).get("error")
                    if rj.exists()
                    else "no admitted frames / recording rejected at inventory"
                )
                body.append(f'<p class="bad">No ROI: {html.escape(str(msg))}</p></div>')
                continue
            masks = load_masks(ctx, sid, cam)
            H, W = roi["native_shape"]
            mean = masks["mean"]
            lo, hi = np.percentile(mean, [1, 99.7])
            name = png(
                img_dir / f"{safe(sid)}_{cam}_mean.png",
                shade_excluded(stretch(mean, lo, hi), masks["roi"]),
            )
            prov = roi["provenance"]
            rej = None
            ov = prov.get("override", {})
            rc = ov.get("rejected_candidate") or {}
            if rc.get("values", {}).get("mla"):
                from .lattice import boxes_from_mla

                _l, rb, _n = boxes_from_mla(rc["values"]["mla"], W, H)
                rej = [b.as_dict() for b in rb]
            body.append(
                f'<div class="atlas" style="width:100%"><img class="zoom" src="img/{name}" '
                f'alt="{sid} {cam} mean of lit frames with ROI boxes">'
                f"{_roi_overlay_svg(roi['boxes'], rej, W, H)}</div>"
            )
            chk = roi.get("image_check", {})
            body.append(
                _prov_table(
                    [
                        ("status", roi["status"]),
                        ("ROI source", prov.get("kind")),
                        ("boxes retained", len(roi["boxes"])),
                        ("ownership rejections", len(roi["ownership_rejections"])),
                        ("box side px", prov.get("box_side_px")),
                        (
                            "lattice used",
                            f"pitch {roi['lattice']['pitch_mean_px']:.2f} px, rotation "
                            f"{roi['lattice']['rotation_deg']:.2f} deg",
                        ),
                        (
                            "re-measured lattice vs used",
                            f"median centre offset "
                            f"{chk.get('centre_offset_median_px') or float('nan'):.1f} px, max "
                            f"{chk.get('centre_offset_max_px') or float('nan'):.1f} px"
                            + (" — CONFLICT" if chk.get("conflict") else ""),
                        ),
                        ("override reason", ov.get("reason")),
                        ("override uncertainty", ov.get("uncertainty")),
                        ("rejected candidate", (rc or {}).get("why")),
                        (
                            "orientation evidence",
                            json.dumps((ov.get("orientation_check") or {}).get("ranked", [])[:2]),
                        ),
                        (
                            "mean image",
                            f"{roi['representative_sample']['lit_frames']} lit frames, seqs "
                            f"{roi['representative_sample']['sampled_seqs'][:6]}...",
                        ),
                    ]
                )
            )
            # representative frames early / mid / late
            frames = [f for f in ctx.frames(sid, cam)]
            q = (
                {r["seq"]: r for r in load_quality(ctx, sid, cam)}
                if ctx.path("quality.sqlite").exists()
                else {}
            )
            lit = [f for f in frames if q.get(f["seq"], {}).get("lit")] or frames
            picks = [lit[0], lit[len(lit) // 2], lit[-1]] if lit else []
            thumbs = []
            for f in picks:
                im = ctx.read(f)
                l2, h2 = np.percentile(im, [1, 99.7])
                n2 = png(
                    img_dir / f"{safe(sid)}_{cam}_seq{f['seq']}.png",
                    shade_excluded(stretch(im, l2, h2), masks["roi"]),
                )
                thumbs.append(
                    f'<div style="flex:1 1 30%"><div class="atlas" style="width:100%">'
                    f'<img class="zoom" src="img/{n2}" alt="seq {f["seq"]}">'
                    f"{_roi_overlay_svg(roi['boxes'], None, W, H)}</div>"
                    f'<div class="mut">seq {f["seq"]}, sensor ts {f["sensor_ts_ns"]} ns'
                    f"</div></div>"
                )
            body.append("<div class='row' style='margin-top:8px'>" + "".join(thumbs) + "</div>")
            body.append("</div>")
        body.append("</div>")
    js = """
const t=(id,cls)=>document.getElementById(id).addEventListener('change',e=>document.querySelectorAll(cls).forEach(x=>x.style.display=e.target.checked?'':'none'));
t('showroi','svg.roi rect:not(.rejcand), svg.roi text');t('showrej','svg.roi .rejcand');
"""
    p = out / "index.html"
    write_bytes(
        p,
        page(
            "Checkpoint: source and ROI",
            f"run {html.escape(str(ctx.run_dir))} — "
            "left/right native frames, exact retained boxes, provenance",
            "".join(body),
            js,
        ),
    )
    return p


def _all_heads(ctx: RunContext) -> list[tuple[str, str]]:
    with sqlite_db(ctx.path("inventory.sqlite")) as con:
        return [(r[0], r[1]) for r in con.execute("SELECT session_id, camera_id FROM heads")]


# ---------------------------------------------------------------------------
# cleaning_holds
# ---------------------------------------------------------------------------


def _timeline_png(ctx: RunContext, sid: str, cam: str, seg: dict[str, Any], path: Path) -> str:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    q = load_quality(ctx, sid, cam)
    t = np.array([r["t_s"] for r in q])
    lab = seg["frame_labels"]
    colors = {"dark": "#555", "stationary": "#1d9e75", "moving": "#d85a30", "unknown": "#ba7517"}
    fig, ax = plt.subplots(3, 1, figsize=(11, 4.6), sharex=True, dpi=100)
    ax[0].plot(t, [r["signal_snr"] for r in q], lw=0.8, color="#185fa5")
    ax[0].set_ylabel("ROI signal\n(x noise)")
    ax[0].set_yscale("symlog")
    sh = [r["shift_px"] if r["shift_px"] is not None else np.nan for r in q]
    ax[1].plot(t, sh, ".", ms=3, color="#333")
    ax[1].axhline(ctx.cfg.quality.still_shift_px, color="#1d9e75", lw=0.7, ls="--")
    ax[1].axhline(ctx.cfg.quality.moving_shift_px, color="#d85a30", lw=0.7, ls="--")
    ax[1].set_ylabel("content shift\npx/frame")
    ax[1].set_ylim(0, 11)
    for r in q:
        ax[2].axvspan(
            r["t_s"] - 0.025,
            r["t_s"] + 0.025,
            color=colors[
                lab[str(r["seq"])] if str(r["seq"]) in lab else lab.get(r["seq"], "unknown")
            ],
            lw=0,
        )
    for h in seg["holds"]:
        ax[2].axvspan(h["t_start_s"], h["t_end_s"], ymin=0.75, ymax=1.0, color="#0b3", lw=0)
    for r in q:
        if r["gap_before_s"] and r["gap_before_s"] > ctx.cfg.quality.max_gap_s:
            for a in ax:
                a.axvline(r["t_s"], color="#d33", lw=0.8)
    ax[2].set_yticks([])
    ax[2].set_ylabel("class / holds")
    ax[2].set_xlabel(
        "seconds from first stored frame (sensor clock); red lines = gaps > "
        f"{ctx.cfg.quality.max_gap_s}s (sequence boundaries)"
    )
    handles = [plt.Rectangle((0, 0), 1, 1, color=c) for c in colors.values()] + [
        plt.Rectangle((0, 0), 1, 1, color="#0b3")
    ]
    ax[2].legend(handles, list(colors) + ["hold"], ncol=5, fontsize=8, loc="lower right")
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path)
    plt.close(fig)
    return path.name


def _region(roi: dict[str, Any], n: int = 3) -> tuple[int, int, int, int]:
    """Native bounds of an n x n block of boxes around the brightest central lenslet."""
    bx = roi["boxes_obj"]
    c = min(bx, key=lambda b: abs(b.i) + abs(b.j))
    sel = [b for b in bx if abs(b.i - c.i) <= n // 2 and abs(b.j - c.j) <= n // 2]
    return (
        min(b.u0 for b in sel) - 6,
        max(b.u1 for b in sel) + 6,
        min(b.v0 for b in sel) - 6,
        max(b.v1 for b in sel) + 6,
    )


def gallery_cleaning(ctx: RunContext, heads: list[tuple[str, str]]) -> Path:
    out = ctx.path("reviews", "cleaning_holds")
    img_dir = out / "img"
    seg = read_json(ctx.path("segments.json"))
    views = load_views(ctx)
    body = [
        _decision_banner(ctx, "cleaning_holds"),
        '<div class="card mut">Raw, dark-corrected and stacked crops of one block of 3x3 '
        "lenslets share ONE linear display scale (stated under each row) so a contrast change "
        "cannot pass for cleaning. The difference image has its own symmetric scale. Variance "
        "is the stack's temporal variance. Click any image for native pixels.</div>",
    ]
    for sid, cam in heads:
        h = seg["heads"][f"{sid}/{cam}"]
        roi = load_roi(ctx, sid, cam)
        masks = load_masks(ctx, sid, cam)
        dark, ddesc = load_dark(ctx, sid, cam)
        body.append(f"<h2>{html.escape(sid)} / {cam}</h2><div class='card'>")
        tl = _timeline_png(ctx, sid, cam, h, img_dir / f"{safe(sid)}_{cam}_timeline.png")
        body.append(f'<img class="zoom" src="img/{tl}" alt="timeline">')
        body.append(
            _prov_table(
                [
                    ("frame classes", json.dumps(h["counts"])),
                    (
                        "holds",
                        ", ".join(
                            f"{x['hold_id'].split('/')[-1]}: {x['frames']} frames, drift <= "
                            f"{x['max_drift_px']:.2f}px"
                            for x in h["holds"]
                        )
                        or "none",
                    ),
                    (
                        "sequences",
                        ", ".join(
                            f"{s['sequence_id'].split('/')[-1]} ({s['frames']} fr, "
                            f"{s['boundary_reason']})"
                            for s in h["sequences"]
                        ),
                    ),
                    ("dark reference", f"{ddesc.get('kind')}: {ddesc.get('policy')}"),
                    (
                        "temporal row noise (dark)",
                        f"{ddesc.get('temporal_row_std', float('nan')):.1f} counts",
                    ),
                    (
                        "residual pixel noise (dark)",
                        f"{ddesc.get('residual_pixel_std_median', float('nan')):.1f} counts",
                    ),
                    ("hot pixels (row-relative)", ddesc.get("hot_pixels")),
                    ("gap pixels in lit frames", json.dumps(ddesc.get("gap_pixels_in_lit_frames"))),
                    ("flat field", ddesc.get("flat", "unavailable")),
                ]
            )
        )
        hv = [v for v in views if v["session_id"] == sid and v["camera_id"] == cam]
        stack = next((v for v in hv if v["kind"] == "stack"), None)
        frame_v = (
            next(
                (
                    v
                    for v in hv
                    if v.get("member_of") == (stack or {}).get("hold_id") and v["kind"] == "frame"
                ),
                None,
            )
            if stack
            else next((v for v in hv if v["kind"] == "frame"), None)
        )
        if frame_v is None:
            body.append('<p class="warn">No views for this head.</p></div>')
            continue
        u0, u1, v0, v1 = _region(roi)
        raw = ctx.read(ctx.frame(sid, cam, frame_v["seq"]))
        bias = float(np.median(raw))
        crops = {"raw minus median bias": raw - bias}
        if dark is not None:
            crops["dark-corrected (provisional in-recording dark)"] = raw - dark
        if stack is not None:
            crops[
                f"static stack of {stack['hold_id'].split('/')[-1]} ({len(stack['seqs'])} frames)"
            ] = view_image(ctx, stack)
        allv = np.concatenate([c[v0:v1, u0:u1].ravel() for c in crops.values()])
        lo, hi = np.percentile(allv, [1, 99.7])
        row = []
        for k, (lab_, c) in enumerate(crops.items()):
            n = png(
                img_dir / f"{safe(sid)}_{cam}_crop{k}.png",
                cv2.resize(
                    stretch(c[v0:v1, u0:u1], lo, hi),
                    None,
                    fx=3,
                    fy=3,
                    interpolation=cv2.INTER_NEAREST,
                ),
            )
            row.append(f'<div><img class="zoom" src="img/{n}"><div class="mut">{lab_}</div></div>')
        body.append(
            f"<div class='row'>{''.join(row)}</div><div class='mut'>shared scale "
            f"[{lo:.0f}, {hi:.0f}] counts above bias/dark; native region u[{u0},{u1}) "
            f"v[{v0},{v1}); frame seq {frame_v['seq']}</div>"
        )
        if dark is not None:
            diff = (raw - bias) - (raw - dark)
            dm = float(np.percentile(np.abs(diff[v0:v1, u0:u1]), 99.5))
            dimg = cv2.applyColorMap(
                stretch(diff[v0:v1, u0:u1], -dm, dm),
                cv2.COLORMAP_COOLWARM if hasattr(cv2, "COLORMAP_COOLWARM") else cv2.COLORMAP_JET,
            )
            n = png(
                img_dir / f"{safe(sid)}_{cam}_diff.png",
                cv2.resize(dimg, None, fx=3, fy=3, interpolation=cv2.INTER_NEAREST),
            )
            extra = (
                f'<div><img class="zoom" src="img/{n}"><div class="mut">raw - corrected '
                f"(= dark - median bias), own scale +-{dm:.0f} counts</div></div>"
            )
            if stack is not None:
                var = np.load(ctx.path(stack["stack_dir"], "var.npy"))
                vm = float(np.nanpercentile(var[v0:v1, u0:u1], 99))
                vimg = cv2.applyColorMap(
                    stretch(np.nan_to_num(var[v0:v1, u0:u1]), 0, vm), cv2.COLORMAP_VIRIDIS
                )
                n2 = png(
                    img_dir / f"{safe(sid)}_{cam}_var.png",
                    cv2.resize(vimg, None, fx=3, fy=3, interpolation=cv2.INTER_NEAREST),
                )
                memb = read_json(ctx.path(stack["stack_dir"], "membership.json"))
                extra += (
                    f'<div><img class="zoom" src="img/{n2}"><div class="mut">stack temporal '
                    f"variance, scale [0, {vm:.0f}] counts^2; lag-1 rho "
                    f"{memb['rho_lag1']:.2f}, n_eff {memb['n_eff']:.1f} of "
                    f"{len(memb['members'])}</div></div>"
                )
            body.append(f"<div class='row' style='margin-top:8px'>{extra}</div>")
            rp = _row_profile_png(raw, dark, masks["roi"], img_dir / f"{safe(sid)}_{cam}_rows.png")
            body.append(
                f'<img class="zoom" src="img/{rp}" alt="row profiles" style="margin-top:8px">'
            )
        body.append("</div>")
    p = out / "index.html"
    write_bytes(
        p,
        page(
            "Checkpoint: cleaning and holds", f"run {html.escape(str(ctx.run_dir))}", "".join(body)
        ),
    )
    return p


def _row_profile_png(raw: np.ndarray, dark: np.ndarray, roi: np.ndarray, path: Path) -> str:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    gap = ~roi
    r1 = np.array([np.median(r[m]) for r, m in zip(raw, gap, strict=True)])
    r2 = np.array([np.median(r[m]) for r, m in zip(raw - dark, gap, strict=True)])
    fig, ax = plt.subplots(figsize=(11, 2.4), dpi=100)
    ax.plot(r1 - np.median(r1), lw=0.6, label="raw (median removed)")
    ax.plot(r2, lw=0.6, label="dark-corrected")
    ax.set_xlabel("native row v")
    ax.set_ylabel("gap-pixel row\nmedian (counts)")
    ax.legend(fontsize=8)
    ax.set_title(
        "Row profile of out-of-ROI pixels: residual banding after dark correction is "
        "per-frame (temporal), not fixed pattern",
        fontsize=9,
    )
    fig.tight_layout()
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path)
    plt.close(fig)
    return path.name


# ---------------------------------------------------------------------------
# features
# ---------------------------------------------------------------------------


def _pick_views(con, sid: str, cam: str, n: int) -> list[str]:
    """Representative and worst views: most identified, a stack, a middle one, the weakest."""
    rows = con.execute(
        "SELECT view_id, accepted, ambiguous, kind FROM views WHERE session_id=? AND "
        "camera_id=? ORDER BY accepted DESC, ambiguous DESC",
        (sid, cam),
    ).fetchall()
    if not rows:
        return []
    picks = [rows[0]["view_id"]]
    stacks = [r["view_id"] for r in rows if r["kind"] == "stack"]
    if stacks and stacks[0] not in picks:
        picks.append(stacks[0])
    mid = rows[len(rows) // 2]["view_id"]
    if mid not in picks:
        picks.append(mid)
    worst = [r["view_id"] for r in rows if r["ambiguous"] > 0][-1:] or [rows[-1]["view_id"]]
    for w in worst:
        if w not in picks:
            picks.append(w)
    return picks[:n]


def gallery_features(ctx: RunContext, heads: list[tuple[str, str]], board: dict | None) -> Path:
    out = ctx.path("reviews", "features")
    img_dir = out / "img"
    views = {v["view_id"]: v for v in load_views(ctx)}
    cov = (
        read_json(ctx.path("coverage", "coverage.json"))
        if ctx.path("coverage", "coverage.json").exists()
        else {}
    )
    atlases = []
    body = [_decision_banner(ctx, "features")]
    if board:
        from .targets import diagram

        rep = None
        for sid, cam in heads:
            m = load_masks(ctx, sid, cam)["mean"]
            roi = load_roi(ctx, sid, cam)
            b = min(roi["boxes_obj"], key=lambda b: abs(b.i) + abs(b.j))
            rep = (
                m[b.v0 - 10 : b.v1 + 10, b.u0 - 10 : b.u1 + 10],
                f"{sid}/{cam} {b.lenslet_id} mean",
            )
            break
        dn = diagram(board, img_dir / "board.png", rep[0] if rep else None, rep[1] if rep else "")
        conf = board.get("confirmation", {})
        body.append(
            f'<div class="card"><h2>Target</h2><div class="row"><div><img class="zoom" '
            f'src="img/{dn.name}"></div><div>'
            + _prov_table(
                [
                    ("target", board["target_id"]),
                    ("squares", board["squares"]),
                    ("inner corners", board["inner_corners"]),
                    ("pitch mm", board["pitch_mm"]),
                    ("orientation", board["orientation_note"]),
                    ("pitch uncertainty", board["uncertainty"]["pitch_mm"]),
                    ("provenance", board["provenance"].get("source")),
                    ("confirmed by", f"{conf.get('by')} at {conf.get('at')}: {conf.get('method')}"),
                ]
            )
            + "</div></div></div>"
        )
    else:
        body.append(
            '<div class="card warn">No confirmed target geometry: corners are shown with '
            "local indices only; no board IDs exist.</div>"
        )
    # coverage overview
    rows = []
    for k, c in cov.items():
        rows.append(
            f"<tr><td>{k}</td><td>{c['lenslets']}</td><td>{c['lenslets_detected']}</td>"
            f"<td>{c['lenslets_identified']}</td><td>{c['local_bin_fraction_detected']:.0%}</td>"
            f"<td>{c['local_bin_fraction_identified']:.0%}</td></tr>"
        )
    body.append(
        '<div class="card"><h2>Coverage</h2><table><tr><th>head</th><th>lenslets</th>'
        "<th>with detected grid corners</th><th>with identified corners</th><th>local bins "
        "detected</th><th>local bins identified</th></tr>"
        + "".join(rows)
        + '</table><div class="mut">Local bins: each box split 6x6; denominator = bins with '
        'valid illuminated pixels. "Detected" counts grid corners of any identity status; '
        'only "identified" observations can enter a fit.</div><div class="row">'
    )
    for k in cov:
        sid, cam = k.split("/")
        body.append(
            f'<div><img class="zoom" src="img/{_coverage_png(ctx, sid, cam, cov[k], img_dir)}">'
            f'<div class="mut">{k}: per-lenslet detected (left) / identified (right) '
            f"corner counts, native lattice layout</div></div>"
        )
    body.append("</div></div>")
    with sqlite_db(ctx.path("observations.sqlite")) as con:
        con.row_factory = _dict_factory
        classes = con.execute(
            "SELECT roi_class, count(*) n FROM tiles GROUP BY roi_class"
        ).fetchall()
        reasons = con.execute(
            "SELECT status, substr(reason,1,90) r, count(*) n FROM observations "
            "GROUP BY status, r ORDER BY n DESC LIMIT 25"
        ).fetchall()
        body.append(
            '<div class="card"><h2>Why corners are not identified</h2><table>'
            + "".join(
                f"<tr><td>{r['status']}</td><td>{html.escape(r['r'] or '')}</td>"
                f"<td>{r['n']}</td></tr>"
                for r in reasons
            )
            + "</table>"
            "<div class='mut'>ROI classes over all views: "
            + ", ".join(f"{c['roi_class']} {c['n']}" for c in classes)
            + "</div></div>"
        )
        for sid, cam in heads:
            for vid in _pick_views(con, sid, cam, MAX_ATLAS_VIEWS):
                atlases.append(_atlas(ctx, con, views[vid], img_dir))
    sel = sorted({a["head"] for a in atlases})
    body.append(
        '<div class="card"><h2>Patch atlas</h2>'
        '<label>view <select id="vsel">'
        + "".join(
            f'<option value="{n}">{html.escape(a["view_id"])} ({a["kind"]}, '
            f"{a['accepted']} acc / {a['ambiguous']} amb)</option>"
            for n, a in enumerate(atlases)
        )
        + "</select></label>"
        '<label><input type="checkbox" class="st" value="accepted" checked> accepted '
        '<span class="good">&#9679;</span></label><label><input type="checkbox" class="st" '
        'value="ambiguous" checked> ambiguous <span class="warn">&#9679;</span></label>'
        '<label><input type="checkbox" class="st" value="rejected"> rejected '
        '<span class="bad">&#9679;</span></label><label><input type="checkbox" id="ell" '
        "checked> covariance ellipses (x10, 1 sigma)</label>"
        '<label><input type="checkbox" id="lbl" checked> IDs</label>'
        f'<span class="mut">{len(sel)} heads. Click a patch for an enlarged native crop '
        "and every observation with its reason. Tiles are shown at 3x; display contrast is "
        "one linear p1-p99.7 stretch per view (display only).</span>"
        '<div id="meta" class="mut" style="margin:6px 0"></div>'
        '<div class="row"><div class="scroll" style="flex:3 1 600px"><div class="atlas" '
        'id="atl"><img id="aimg"><svg id="asvg"></svg></div></div>'
        '<div id="detail" style="flex:1 1 320px"><div class="mut">Click a patch.</div>'
        "</div></div></div>"
    )
    data = json.dumps(atlases, default=float)
    js = _ATLAS_JS.replace("__DATA__", data)
    p = out / "index.html"
    write_bytes(
        p,
        page(
            "Checkpoint: patches, corner identities and coverage",
            f"run {html.escape(str(ctx.run_dir))}",
            "".join(body),
            js,
        ),
    )
    return p


_ATLAS_JS = r"""
const A=__DATA__;const col={accepted:'#1fbf7a',ambiguous:'#f0a020',rejected:'#ff4040'};
const img=document.getElementById('aimg'),svg=document.getElementById('asvg');let cur=0;
function vis(){return new Set([...document.querySelectorAll('.st')].filter(x=>x.checked).map(x=>x.value));}
function draw(){const a=A[cur];img.src='img/'+a.image;img.width=a.w;img.height=a.h;
svg.setAttribute('width',a.w);svg.setAttribute('height',a.h);svg.setAttribute('viewBox',`0 0 ${a.w} ${a.h}`);
const S=vis(),E=document.getElementById('ell').checked,L=document.getElementById('lbl').checked;let s='';
a.tiles.forEach((t,k)=>{s+=`<rect x="${t.x}" y="${t.y}" width="${t.s}" height="${t.s}" fill="transparent" stroke="${t.cls=='identified'?'#1fbf7a':t.cls=='unanchored'||t.cls=='ambiguous'?'#f0a020':'#666'}" stroke-width="1" data-k="${k}" style="cursor:pointer"><title>${t.id} ${t.cls}: ${t.reason}</title></rect>`;
s+=`<text x="${t.x+2}" y="${t.y+10}" font-size="9" fill="#9ff" pointer-events="none">${t.id.slice(1)} ${t.cls}</text>`;
t.obs.forEach(o=>{if(!S.has(o.st))return;const r=o.st=='rejected'?2:4;
s+=`<circle cx="${o.x}" cy="${o.y}" r="${r}" fill="none" stroke="${col[o.st]}" stroke-width="1.3" pointer-events="none"/>`;
if(E&&o.e&&o.st!='rejected')s+=`<ellipse cx="${o.x}" cy="${o.y}" rx="${o.e[0]}" ry="${o.e[1]}" transform="rotate(${o.e[2]} ${o.x} ${o.y})" fill="none" stroke="#6cf" stroke-width="0.8" pointer-events="none"/>`;
if(L&&o.st!='rejected'&&o.lab)s+=`<text x="${o.x+4}" y="${o.y-4}" font-size="8" fill="${o.st=='accepted'?'#bfffe0':'#ffe2a0'}" pointer-events="none">${o.lab}</text>`;});});
svg.innerHTML=s;svg.querySelectorAll('rect').forEach(r=>r.addEventListener('click',()=>detail(+r.dataset.k)));
document.getElementById('meta').textContent=`${a.view_id} | kind ${a.kind} | preprocessing ${a.candidate} | seqs ${a.seqs.slice(0,8).join(',')}${a.seqs.length>8?'…':''} | t=${a.t_s.toFixed(3)}s | noise ${a.noise.toFixed(1)} counts | display scale [${a.lo.toFixed(0)}, ${a.hi.toFixed(0)}] | orientation convention: ${a.convention}`;}
function detail(k){if(!img.complete||!img.naturalWidth){img.addEventListener('load',()=>detail(k),{once:true});return;}const a=A[cur],t=a.tiles[k],d=document.getElementById('detail');const Z=Math.max(1,Math.min(3,320/t.s));
let h=`<b>${t.id}</b> <span class="pill">${t.cls}</span><div class="mut">${t.reason}</div><div class="mut">native box u[${t.u0},${t.u0+t.n}) v[${t.v0},${t.v0+t.n}) | SNR ${t.snr.toFixed(1)}</div><canvas id="cz" width="${t.s*Z}" height="${t.s*Z}"></canvas><table><tr><th>status</th><th>u,v (native)</th><th>id</th><th>sd px</th><th>reason</th></tr>`;
t.obs.forEach(o=>{h+=`<tr><td class="${o.st=='accepted'?'good':o.st=='rejected'?'bad':'warn'}">${o.st}</td><td>${o.u.toFixed(2)}, ${o.v.toFixed(2)}</td><td>${o.lab||''}</td><td>${o.sd||''}</td><td>${o.r}</td></tr>`});
d.innerHTML=h+'</table>';const c=document.getElementById('cz').getContext('2d');c.imageSmoothingEnabled=false;
c.drawImage(img,t.x,t.y,t.s,t.s,0,0,t.s*Z,t.s*Z);t.obs.forEach(o=>{c.strokeStyle=col[o.st];c.lineWidth=1.5;c.beginPath();c.arc((o.x-t.x)*Z,(o.y-t.y)*Z,o.st=='rejected'?4:8,0,7);c.stroke();});}
document.getElementById('vsel').addEventListener('change',e=>{cur=+e.target.value;draw();});
document.querySelectorAll('.st,#ell,#lbl').forEach(x=>x.addEventListener('change',draw));draw();
"""


def _atlas(ctx: RunContext, con, view: dict[str, Any], img_dir: Path) -> dict[str, Any]:
    sid, cam = view["session_id"], view["camera_id"]
    roi = load_roi(ctx, sid, cam)
    img = view_image(ctx, view)
    tiles_db = {
        r["lenslet_id"]: r
        for r in con.execute("SELECT * FROM tiles WHERE view_id=?", (view["view_id"],)).fetchall()
    }
    boxes = [
        b
        for b in roi["boxes_obj"]
        if tiles_db.get(b.lenslet_id, {}).get("roi_class") not in (None, "empty")
    ]
    boxes.sort(key=lambda b: (b.j, b.i))
    if not boxes:
        boxes = roi["boxes_obj"][:1]
    n = max(b.u1 - b.u0 for b in boxes)
    s = n * ATLAS_SCALE
    ncol = max(1, int(np.ceil(np.sqrt(len(boxes) * 1.3))))
    nrow = int(np.ceil(len(boxes) / ncol))
    vals = np.concatenate([img[b.v0 : b.v1, b.u0 : b.u1].ravel() for b in boxes])
    lo, hi = (float(x) for x in np.percentile(vals, [1, 99.7]))
    canvas = np.zeros((nrow * (s + 4), ncol * (s + 4)), np.uint8)
    tiles = []
    obs_by = {}
    for o in con.execute("SELECT * FROM observations WHERE view_id=?", (view["view_id"],)):
        obs_by.setdefault(o["lenslet_id"], []).append(o)
    for k, b in enumerate(boxes):
        r, c = divmod(k, ncol)
        x0, y0 = c * (s + 4), r * (s + 4)
        crop = stretch(img[b.v0 : b.v1, b.u0 : b.u1], lo, hi)
        canvas[y0 : y0 + crop.shape[0] * ATLAS_SCALE, x0 : x0 + crop.shape[1] * ATLAS_SCALE] = (
            cv2.resize(crop, None, fx=ATLAS_SCALE, fy=ATLAS_SCALE, interpolation=cv2.INTER_NEAREST)
        )
        td = tiles_db.get(b.lenslet_id, {})
        ob = []
        for o in obs_by.get(b.lenslet_id, []):
            x = x0 + (o["u"] - b.u0 + 0.5) * ATLAS_SCALE
            y = y0 + (o["v"] - b.v0 + 0.5) * ATLAS_SCALE
            e = sd = None
            if o["cov_available"] and o["status"] != "rejected":
                C = np.array([[o["cuu"], o["cuv"]], [o["cuv"], o["cvv"]]])
                w, V = np.linalg.eigh(C)
                w = np.sqrt(np.maximum(w, 0))
                e = [
                    float(w[1] * 10 * ATLAS_SCALE),
                    float(w[0] * 10 * ATLAS_SCALE),
                    float(np.degrees(np.arctan2(V[1, 1], V[0, 1]))),
                ]
                sd = f"{w[1]:.2f}/{w[0]:.2f}"
            ev = json.loads(o["evidence"] or "{}")
            lab = o["feature"] or (
                ("ij " + ",".join(str(x) for x in ev["local_ij"]))
                if ev.get("local_ij") and ev["local_ij"][0] is not None
                else ""
            )
            ob.append(
                {
                    "x": round(x, 1),
                    "y": round(y, 1),
                    "u": o["u"],
                    "v": o["v"],
                    "st": o["status"],
                    "r": o["reason"],
                    "lab": lab,
                    "e": e,
                    "sd": sd,
                }
            )
        tiles.append(
            {
                "id": b.lenslet_id,
                "x": x0,
                "y": y0,
                "s": s,
                "n": n,
                "u0": b.u0,
                "v0": b.v0,
                "cls": td.get("roi_class", "?"),
                "reason": td.get("reason", ""),
                "snr": td.get("snr") or 0.0,
                "obs": ob,
            }
        )
    name = png(img_dir / f"atlas_{safe(view['view_id'])}.png", canvas)
    vrow = con.execute("SELECT * FROM views WHERE view_id=?", (view["view_id"],)).fetchone()
    conv = json.loads(vrow["convention"] or "null")
    return {
        "view_id": view["view_id"],
        "head": f"{sid}/{cam}",
        "kind": view["kind"],
        "candidate": view["candidate"],
        "seqs": view["seqs"],
        "t_s": view["t_s"],
        "noise": float(view["noise_px"]),
        "image": name,
        "w": int(canvas.shape[1]),
        "h": int(canvas.shape[0]),
        "lo": lo,
        "hi": hi,
        "tiles": tiles,
        "accepted": vrow["accepted"],
        "ambiguous": vrow["ambiguous"],
        "convention": (
            f"I axis at {conv['I_axis_image_angle_deg']:.1f} deg"
            if conv
            else "none (no full-extent patch in this view)"
        ),
    }


def _coverage_png(ctx: RunContext, sid: str, cam: str, c: dict[str, Any], img_dir: Path) -> str:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    per = c["per_lenslet"]
    ii = [p["i"] for p in per.values()]
    jj = [p["j"] for p in per.values()]
    fig, ax = plt.subplots(1, 2, figsize=(8, 3.2), dpi=100)
    for a, key in zip(ax, ("detected", "identified"), strict=True):
        grid = np.full((max(jj) - min(jj) + 1, max(ii) - min(ii) + 1), np.nan)
        for p in per.values():
            grid[p["j"] - min(jj), p["i"] - min(ii)] = p[key]
        im = a.imshow(
            grid,
            cmap="viridis",
            extent=(min(ii) - 0.5, max(ii) + 0.5, max(jj) + 0.5, min(jj) - 0.5),
        )
        a.set_title(f"{key} corners per lenslet", fontsize=9)
        a.set_xlabel("lenslet i (+u)")
        a.set_ylabel("lenslet j (+v)")
        fig.colorbar(im, ax=a, fraction=0.046)
    fig.suptitle(f"{sid}/{cam}  (white = no retained box)", fontsize=9)
    fig.tight_layout()
    path = img_dir / f"coverage_{safe(sid)}_{cam}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path)
    plt.close(fig)
    return path.name


def build(ctx: RunContext, checkpoint: str, heads: list[tuple[str, str]], board=None) -> Path:
    if checkpoint == "source_roi":
        return gallery_source_roi(ctx, heads)
    if checkpoint == "cleaning_holds":
        return gallery_cleaning(ctx, heads)
    if checkpoint == "features":
        return gallery_features(ctx, heads, board)
    raise ValueError(f"unknown checkpoint {checkpoint}")


def index(ctx: RunContext) -> Path:
    """Run-level report page linking every checkpoint with its decision state."""
    rows = []
    for cp in CHECKPOINTS:
        st = decision_state(ctx, cp)
        exists = ctx.path("reviews", cp, "index.html").exists()
        link = f'<a href="reviews/{cp}/index.html">{cp}</a>' if exists else cp
        rows.append(
            f"<tr><td>{link}</td><td>{st['state']}</td><td>{st.get('reviewer') or ''}"
            f"</td><td>{html.escape(CHECKPOINTS[cp]['holds'])}</td></tr>"
        )
    stages = []
    for p in sorted(ctx.path("stages").glob("*.json")):
        r = read_json(p)
        stages.append(
            f"<tr><td>{r['stage']}</td><td>{r['completed']}</td><td><code>"
            f"{r['fingerprint']}</code></td><td><code>{html.escape(json.dumps(r['summary'], default=str)[:400])}"
            f"</code></td></tr>"
        )
    run = read_json(ctx.path("run.json")) if ctx.path("run.json").exists() else {}
    body = (
        f'<div class="card"><b>Status:</b> {html.escape(str(run.get("status")))}<br>'
        f'<span class="mut">{html.escape(str(run.get("status_detail", "")))}</span></div>'
        f'<div class="card"><h2>Review checkpoints</h2><table><tr><th>checkpoint</th>'
        f"<th>decision</th><th>reviewer</th><th>holds</th></tr>{''.join(rows)}</table></div>"
        f'<div class="card"><h2>Stages</h2><table><tr><th>stage</th><th>completed</th>'
        f"<th>fingerprint</th><th>summary</th></tr>{''.join(stages)}</table></div>"
    )
    p = ctx.path("report", "index.html")
    write_bytes(
        p,
        page(
            f"Offline calibration run: {ctx.dataset.m.dataset_id}",
            "development_only pilot: provisional, never an accepted calibration"
            if ctx.cfg.development_only
            else "",
            body,
        ).replace(b'href="reviews/', b'href="../reviews/'),
    )
    return p
