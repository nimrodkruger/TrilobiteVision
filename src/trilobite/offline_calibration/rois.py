"""Stage: resolve each recording/camera's retained lenslet ROIs and freeze them.

Admission rule (architecture section 2): crop scale, pitch, rotation, offsets,
reference size and orientation come from **that recording's** JSON. Missing or
conflicting values are an actionable `MetadataError` for that head, recorded
before any ROI-dependent processing; there is no default and no reuse of
another recording's value.

The only alternative is an entry in the explicit pilot-overrides file attached
to that exact (session, camera) -- development only, status `provisional`.

Outputs per head under `lattice/<session>/<camera>/`:
  roi.json      boxes, lattice, provenance of every value, fingerprint
  roi_mask.npy  exact union of retained boxes (bool [v,u])
  valid_mask.npy  roi_mask AND illuminated (optical-validity) pixels
  labels.npy    int32 box index per pixel, -1 outside
  mean.npy / max.npy  representative images (float32) for review overlays
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from scipy import ndimage as ndi

from .artifacts import fingerprint, read_json, write_json, write_npy
from .context import RunContext
from .contracts import MetadataError, RoiBox
from .inventory import heads as inventory_heads
from .lattice import (
    Lattice,
    boxes_from_lattice,
    boxes_from_mla,
    check_ownership,
    compare_lattices,
    fit_lattice,
    label_image,
    micro_image_centroids,
)
from .quality import frame_signal, is_lit

REQUIRED_MLA = (
    "pitch_px",
    "rotation_deg",
    "offset_x",
    "offset_y",
    "crop_scale",
    "reference_width",
    "reference_height",
    "reference_rotate_deg",
    "reference_flip_horizontal",
    "reference_flip_vertical",
)


def find_mla_metadata(
    journal: dict[str, Any], camera_id: str
) -> tuple[dict | None, list[str], str]:
    """Search a recording journal for this camera's MLA snapshot.

    Returns (values-with-source, missing_fields, where-looked). Looks in
    `heads.<cam>`, `plan.geometry.<cam>`, `plan.mla.<cam>`, `pipeline.<cam>.mla`
    and any nested dict named `mla` that carries `crop_scale`.
    """
    found: list[tuple[str, dict]] = []

    def walk(o: Any, path: str) -> None:
        if isinstance(o, dict):
            if "crop_scale" in o and "pitch_px" in o:
                found.append((path, o))
            for k, v in o.items():
                walk(v, f"{path}.{k}" if path else k)
        elif isinstance(o, list):
            for n, v in enumerate(o):
                walk(v, f"{path}[{n}]")

    walk(journal, "")
    # Only snapshots that name this camera in their path count: one head's
    # geometry is never applied to another.
    cands = [(p, d) for p, d in found if camera_id in p.split(".")]
    looked = "recording.json (all nested dicts carrying crop_scale+pitch_px)"
    if not cands:
        return None, list(REQUIRED_MLA), looked
    if len(cands) > 1 and any(d != cands[0][1] for _, d in cands):
        raise MetadataError(f"conflicting MLA snapshots for {camera_id}: {[p for p, _ in cands]}")
    path, d = cands[0]
    missing = [k for k in REQUIRED_MLA if k not in d or d[k] is None]
    vals = {k: d[k] for k in REQUIRED_MLA if k in d}
    return (
        {"values": vals, "source": {k: f"recording.json:{path}.{k}" for k in vals}},
        missing,
        looked,
    )


def representative_images(
    ctx: RunContext,
    sid: str,
    cam: str,
    max_frames: int = 80,
) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """Mean and max of lit frames sampled evenly over the recording."""
    frames = ctx.frames(sid, cam)
    if not frames:
        raise MetadataError(f"{sid}/{cam}: no admitted frames")
    step = max(1, len(frames) // (max_frames * 3))
    acc = None
    mx = None
    n_lit = 0
    used = []
    for f in frames[::step]:
        img = ctx.read(f)
        sig = frame_signal(img)
        if not is_lit(sig):
            continue
        x = img - sig["bias"]
        acc = x.astype(np.float64) if acc is None else acc + x
        mx = x if mx is None else np.maximum(mx, x)
        n_lit += 1
        used.append(int(f["seq"]))
        if n_lit >= max_frames:
            break
    if acc is None:
        h, w = frames[0]["height"], frames[0]["width"]
        return (
            np.zeros((h, w), np.float32),
            np.zeros((h, w), np.float32),
            {"lit_frames": 0, "sampled_seqs": []},
        )
    return (
        (acc / n_lit).astype(np.float32),
        mx.astype(np.float32),
        {"lit_frames": n_lit, "sampled_seqs": used, "sampling_step": step},
    )


def validity_mask(mean_img: np.ndarray, boxes: list[RoiBox], fraction: float) -> np.ndarray:
    """Illuminated pixels inside each box: smoothed mean above `fraction` of that box's peak."""
    s = ndi.gaussian_filter(mean_img.astype(np.float64), 3.0)
    out = np.zeros(mean_img.shape, bool)
    for b in boxes:
        t = s[b.v0 : b.v1, b.u0 : b.u1]
        peak = float(np.percentile(t, 99))
        if peak <= 0:
            continue
        out[b.v0 : b.v1, b.u0 : b.u1] = t >= fraction * peak
    return out


def load_overrides(ctx: RunContext) -> dict[tuple[str, str], dict[str, Any]]:
    p = ctx.dataset.resolve(ctx.cfg.pilot_overrides)
    if p is None:
        return {}
    if not p.exists():
        raise MetadataError(
            f"pilot_overrides file {p} named in the manifest does not exist. "
            f"Generate it with `trilobite-calibrate pilot-overrides`."
        )
    data = read_json(p)
    out = {}
    for e in data.get("entries", []):
        if e.get("status") != "provisional":
            raise MetadataError(
                f"override {e.get('session_id')}/{e.get('camera_id')} has status "
                f"{e.get('status')!r}; pilot overrides must be 'provisional'"
            )
        out[(e["session_id"], e["camera_id"])] = e
    return out


def run(ctx: RunContext) -> dict[str, Any]:
    overrides = load_overrides(ctx)
    summary: dict[str, Any] = {"heads": {}, "errors": []}
    for k, h in enumerate(inventory_heads(ctx)):
        sid, cam = h["session_id"], h["camera_id"]
        ctx.progress.emit("rois", k, 0, "heads", head=f"{sid}/{cam}")
        H, W = int(h["height"]), int(h["width"])
        journal = read_json(Path(ctx.dataset.session_path(sid)) / "recording.json")
        out_dir = ctx.path("lattice", sid, cam)
        try:
            meta, missing, looked = find_mla_metadata(journal, cam)
        except MetadataError as exc:
            summary["errors"].append({"head": f"{sid}/{cam}", "error": str(exc)})
            write_json(out_dir / "roi.json", {"status": "unavailable", "error": str(exc)})
            continue
        mean, mx, sample = representative_images(ctx, sid, cam)
        provenance: dict[str, Any] = {"looked_in": looked}
        provisional = False
        if meta is not None and not missing:
            lat, boxes, note = boxes_from_mla(meta["values"], W, H)
            provenance.update(
                {
                    "kind": "recording_metadata",
                    "sources": meta["source"],
                    "values": meta["values"],
                    **note,
                }
            )
        else:
            ov = overrides.get((sid, cam))
            if ov is None:
                err = (
                    f"{sid}/{cam}: required ROI metadata missing from {looked}: "
                    f"{', '.join(missing)}. No default crop scale or lattice is applied. "
                    f"Fix acquisition metadata capture, or (pilot development only) "
                    f"attach an explicit entry for this recording/camera in a "
                    f"pilot-overrides file."
                )
                summary["errors"].append({"head": f"{sid}/{cam}", "error": err})
                write_json(
                    out_dir / "roi.json",
                    {"status": "unavailable", "error": err, "missing_fields": missing},
                )
                continue
            provisional = True
            vals = ov["values"]
            if "mla" in vals:
                lat, boxes, note = boxes_from_mla(vals["mla"], W, H)
            else:
                lat = Lattice.from_dict(vals["lattice_native"])
                boxes = boxes_from_lattice(lat, float(vals["crop_scale"]), W, H)
                note = {
                    "box_side_px": boxes[0].u1 - boxes[0].u0 if boxes else None,
                    "semantics": "image-measured native lattice; crop_origin rounding",
                }
            provenance.update(
                {
                    "kind": f"pilot_override:{ov['kind']}",
                    "override": ov,
                    "missing_fields": missing,
                    **note,
                }
            )
        boxes, ownership = check_ownership(boxes)
        valid_frac = ctx.cfg.detection.aperture_fraction
        roi_mask = label_image(boxes, (H, W)) >= 0
        valid = (
            validity_mask(mean, boxes, valid_frac) & roi_mask
            if sample["lit_frames"]
            else np.zeros((H, W), bool)
        )
        check: dict[str, Any] = {}
        try:
            meas, fit = fit_lattice(micro_image_centroids(mean, lat.pitch), (H, W))
            check = {
                "measured_lattice": meas.as_dict(),
                "fit": fit,
                **compare_lattices(lat, meas, boxes),
            }
            check["conflict"] = bool(
                check["centre_offset_median_px"] is not None
                and check["centre_offset_median_px"] > 0.1 * lat.pitch
            )
        except ValueError as exc:
            check = {"error": str(exc)}
        doc = {
            "status": "provisional" if provisional else "frozen",
            "session_id": sid,
            "camera_id": cam,
            "native_shape": [H, W],
            "lattice": lat.as_dict(),
            "boxes": [b.as_dict() for b in boxes],
            "ownership_rejections": ownership,
            "provenance": provenance,
            "image_check": check,
            "representative_sample": sample,
            "valid_mask_rule": f"smoothed mean >= {valid_frac} x box p99",
            "roi_pixels": int(roi_mask.sum()),
            "valid_pixels": int(valid.sum()),
        }
        doc["fingerprint"] = fingerprint({k: doc[k] for k in ("lattice", "boxes", "provenance")})
        write_npy(out_dir / "roi_mask.npy", roi_mask)
        write_npy(out_dir / "valid_mask.npy", valid)
        write_npy(out_dir / "labels.npy", label_image(boxes, (H, W)))
        write_npy(out_dir / "mean.npy", mean)
        write_npy(out_dir / "max.npy", mx)
        write_json(out_dir / "roi.json", doc)
        summary["heads"][f"{sid}/{cam}"] = {
            "status": doc["status"],
            "boxes": len(boxes),
            "kind": provenance["kind"],
            "lattice_conflict": check.get("conflict"),
            "centre_offset_median_px": check.get("centre_offset_median_px"),
        }
    if not summary["heads"]:
        raise MetadataError(
            "no recording/camera has resolvable ROI metadata:\n  "
            + "\n  ".join(e["error"] for e in summary["errors"])
        )
    return summary


def load_roi(ctx: RunContext, sid: str, cam: str) -> dict[str, Any] | None:
    p = ctx.path("lattice", sid, cam, "roi.json")
    if not p.exists():
        return None
    d = read_json(p)
    if d.get("status") not in ("frozen", "provisional"):
        return None
    d["boxes_obj"] = [RoiBox(**b) for b in d["boxes"]]
    return d


def load_masks(ctx: RunContext, sid: str, cam: str) -> dict[str, np.ndarray]:
    base = ctx.path("lattice", sid, cam)
    return {
        "roi": np.load(base / "roi_mask.npy"),
        "valid": np.load(base / "valid_mask.npy"),
        "labels": np.load(base / "labels.npy"),
        "mean": np.load(base / "mean.npy"),
    }


def available_heads(ctx: RunContext) -> list[tuple[str, str]]:
    out = []
    for h in inventory_heads(ctx):
        if load_roi(ctx, h["session_id"], h["camera_id"]) is not None:
            out.append((h["session_id"], h["camera_id"]))
    return out
