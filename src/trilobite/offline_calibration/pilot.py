"""TEMPORARY pilot exception (architecture section 13): build pilot-overrides.json.

Only for recordings whose own journal lacks the ROI metadata. For each such
(session, camera) this writes one explicit, `provisional` entry naming the
missing fields, every source file/field used, the coordinate transform, the
reason, an uncertainty statement and the image evidence. Nothing is applied
silently: the ROI stage reads only entries attached to that exact recording.

Candidate order per camera:

1. A still sidecar the operator names explicitly (`--still left=PATH`), never
   one found by directory proximity. It must be non-empty, parseable, carry
   `pipeline.mla`, and have readable pixels. Its orientation is verified by
   correlating its pixels against the recording's mean image under all eight
   dihedral transforms; the declared orientation must win.
2. If that candidate's lattice visibly disagrees with the micro-image centres
   measured in this recording (median centre offset > 10 % of pitch), the
   entry becomes `still_sidecar_adjusted`: lattice from the image fit, crop
   scale from the sidecar, with the rejected candidate kept for review.
3. Without any credible same-camera metadata: `image_estimate`, a lattice
   measured from this camera's own imagery and a crop scale equal to the
   largest centred square inside the measured aperture. Recorded as an
   estimate, not as recording-derived settings.

No left geometry is ever applied to the right camera, and no default crop
scale exists anywhere in this code.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import numpy as np
from scipy import ndimage as ndi

from .artifacts import read_json, write_json
from .context import RunContext
from .inventory import heads as inventory_heads
from .lattice import (
    aperture_profile,
    boxes_from_lattice,
    boxes_from_mla,
    compare_lattices,
    fit_lattice,
    micro_image_centroids,
    orient_image,
)
from .rois import REQUIRED_MLA, find_mla_metadata, representative_images

CONFLICT_FRACTION = 0.10
APERTURE_LEVEL = 0.25


def inspect_still(json_path: Path) -> dict[str, Any]:
    """Validate a still sidecar + pixels. Returns findings; never raises."""
    json_path = Path(json_path)
    out: dict[str, Any] = {"json": str(json_path), "usable": False, "problems": []}
    if not json_path.exists():
        out["problems"].append("sidecar does not exist")
        return out
    if json_path.stat().st_size == 0:
        out["problems"].append("sidecar JSON is zero bytes")
    else:
        try:
            meta = json.loads(json_path.read_text(encoding="utf-8"))
            out["meta"] = meta
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            out["problems"].append(f"sidecar JSON unreadable: {exc}")
    npy = json_path.with_suffix(".npy")
    out["npy"] = str(npy)
    if not npy.exists():
        out["problems"].append("pixel file missing")
    elif npy.stat().st_size == 0:
        out["problems"].append("pixel .npy is zero bytes: no image exists")
    else:
        try:
            out["pixels_shape"] = list(np.load(npy, mmap_mode="r").shape)
        except Exception as exc:  # noqa: BLE001
            out["problems"].append(f"pixel .npy unreadable: {exc}")
    mla = (out.get("meta") or {}).get("pipeline", {}).get("mla")
    if out.get("meta") is not None and not mla:
        out["problems"].append("sidecar has no pipeline.mla")
    if mla:
        miss = [k for k in REQUIRED_MLA if k not in mla]
        if miss:
            out["problems"].append(f"pipeline.mla lacks {miss}")
        out["mla"] = {k: mla[k] for k in REQUIRED_MLA if k in mla}
        acq = out["meta"].get("acquisition", {}).get("sensor_metadata", {})
        out["declared_orientation"] = {
            k: acq.get(k) for k in ("rotate_deg", "flip_horizontal", "flip_vertical")
        }
    out["usable"] = not out["problems"]
    return out


def orientation_evidence(
    still_px: np.ndarray, native_mean: np.ndarray, declared: dict[str, Any]
) -> dict[str, Any]:
    """Correlate a still against the native mean under all 8 dihedral transforms."""

    def z(a: np.ndarray) -> np.ndarray:
        a = ndi.gaussian_filter(a.astype(np.float64), 6)
        a = a - a.mean()
        return a / (np.linalg.norm(a) + 1e-12)

    zm = z(native_mean)
    scores = []
    for rot in (0, 90, 180, 270):
        for fh in (False, True):
            o = orient_image(native_mean, rot, fh, False)
            if o.shape != still_px.shape:
                continue
            scores.append(
                {
                    "rotate_deg": rot,
                    "flip_horizontal": fh,
                    "flip_vertical": False,
                    "corr": float((z(o) * z(still_px)).sum()),
                }
            )
    del zm
    scores.sort(key=lambda s: -s["corr"])
    best = scores[0] if scores else None
    dec = {
        "rotate_deg": int(declared.get("rotate_deg") or 0) % 360,
        "flip_horizontal": bool(declared.get("flip_horizontal")),
        "flip_vertical": bool(declared.get("flip_vertical")),
    }
    agrees = bool(
        best
        and best["rotate_deg"] == dec["rotate_deg"]
        and best["flip_horizontal"] == dec["flip_horizontal"]
        and not dec["flip_vertical"]
    )
    margin = (scores[0]["corr"] - scores[1]["corr"]) if len(scores) > 1 else None
    return {"declared": dec, "ranked": scores, "declared_is_best": agrees, "margin": margin}


def measure_lattice(mean: np.ndarray, mx: np.ndarray) -> tuple[Any, dict, list[dict]]:
    """Fit the lattice on the mean and on the smoothed max image; keep the
    lower centroid residual. Both are content-biased; both are recorded."""
    alts = []
    for name, img in (
        ("mean_of_lit_frames", mean),
        ("smoothed_max_of_lit_frames", ndi.gaussian_filter(mx, 8)),
    ):
        try:
            lat, fit = fit_lattice(micro_image_centroids(img), img.shape)
            alts.append({"image": name, "lattice": lat, "fit": fit})
        except (ValueError, np.linalg.LinAlgError) as exc:
            alts.append({"image": name, "error": str(exc)})
    ok = [a for a in alts if "lattice" in a]
    if not ok:
        raise ValueError(f"lattice could not be measured: {alts}")
    best = min(ok, key=lambda a: a["fit"]["residual_median_px"])
    rec = [
        {
            "image": a["image"],
            **(
                {"lattice": a["lattice"].as_dict(), "fit": a["fit"], "chosen": a is best}
                if "lattice" in a
                else {"error": a["error"]}
            ),
        }
        for a in alts
    ]
    return best["lattice"], {**best["fit"], "image": best["image"]}, rec


def still_orientation(stills: list[dict[str, Any]], means: dict) -> dict[str, Any] | None:
    """Verify a camera's still orientation once, against the recording that
    gives the clearest decision. Dark stills cannot show orientation."""
    from .quality import frame_signal

    usable = [s for s in stills if s["usable"]]
    if not usable:
        return None
    lit = sorted(
        (
            (frame_signal(np.load(s["npy"]).astype(np.float32))["signal_snr"], n)
            for n, s in enumerate(usable)
        ),
        reverse=True,
    )
    s0 = usable[lit[0][1]]
    px = np.load(s0["npy"]).astype(np.float32)
    best = None
    for (sid, _cam), (mean, _mx, sample) in means.items():
        if sample["lit_frames"] < 5:
            continue
        ev = orientation_evidence(px, mean, s0["declared_orientation"])
        ev["against_recording"] = sid
        if best is None or (ev["margin"] or 0) > (best["margin"] or 0):
            best = ev
    if best is not None:
        best.update({"still_used": s0["json"], "still_signal_snr": lit[0][0]})
    return best


def build(
    ctx: RunContext, stills: dict[str, list[Path]], reviewer_note: str = ""
) -> dict[str, Any]:
    entries = []
    report = []
    still_info = {cam: [inspect_still(p) for p in paths] for cam, paths in stills.items()}
    hs = inventory_heads(ctx)
    means = {
        (h["session_id"], h["camera_id"]): representative_images(
            ctx, h["session_id"], h["camera_id"], max_frames=150
        )
        for h in hs
    }
    orient_ev = {
        cam: still_orientation(ss, {k: v for k, v in means.items() if k[1] == cam})
        for cam, ss in still_info.items()
    }
    for h in hs:
        sid, cam = h["session_id"], h["camera_id"]
        H, W = int(h["height"]), int(h["width"])
        journal = read_json(Path(ctx.dataset.session_path(sid)) / "recording.json")
        meta, missing, _ = find_mla_metadata(journal, cam)
        if meta is not None and not missing:
            report.append(f"{sid}/{cam}: recording metadata present; no override")
            continue
        mean, mx, sample = means[(sid, cam)]
        if sample["lit_frames"] < 5:
            report.append(
                f"{sid}/{cam}: only {sample['lit_frames']} lit frames; no image "
                f"evidence for any override -> stays full-frame inspection only"
            )
            continue
        meas, fit, lattice_alternatives = measure_lattice(mean, mx)
        meas_d = meas.as_dict()
        entry: dict[str, Any] = {
            "session_id": sid,
            "camera_id": cam,
            "status": "provisional",
            "missing_fields": missing,
            "reason": "recording journal carries no per-recording MLA/crop snapshot "
            "(acquisition metadata bug, architecture section 12/13)",
            "image_evidence": {
                "measured_lattice": meas_d,
                "fit": fit,
                "lit_frames_used": sample["lit_frames"],
                "sampled_seqs": sample["sampled_seqs"][:20],
            },
        }
        usable = [s for s in still_info.get(cam, []) if s["usable"]]
        unusable = [s for s in still_info.get(cam, []) if not s["usable"]]
        entry["stills_rejected"] = [
            {"json": s["json"], "problems": s["problems"]} for s in unusable
        ]
        candidate = None
        if usable:
            mlas = [s["mla"] for s in usable]
            if any(m != mlas[0] for m in mlas):
                entry["still_conflict"] = "named still sidecars disagree on pipeline.mla"
            else:
                # Orientation is verified on the still with the most signal; a
                # dark still cannot show which way round it is.
                ev = orient_ev.get(cam) or {
                    "declared_is_best": False,
                    "note": "no lit still/recording pair to verify orientation; candidate unusable",
                }
                mla = dict(mlas[0])
                lat_s, boxes_s, note = boxes_from_mla(mla, W, H)
                cmp = compare_lattices(lat_s, meas, boxes_s)
                candidate = {
                    "sources": [
                        {"path": s["json"], "field": f"pipeline.mla.{k}", "value": mla[k]}
                        for s in usable
                        for k in mla
                    ],
                    "values": {"mla": mla},
                    "orientation_check": ev,
                    "transform": f"reference frame {mla['reference_width']}x"
                    f"{mla['reference_height']} rotated "
                    f"{mla['reference_rotate_deg']} deg CW from native "
                    f"(inverse applied exactly to integer boxes)",
                    "lattice_vs_image": cmp,
                    "box_note": note,
                }
                if not ev["declared_is_best"]:
                    entry["still_conflict"] = (
                        "still pixels do not match the recording under the declared orientation"
                    )
                    candidate = {**candidate, "rejected_because": entry["still_conflict"]}
        if candidate and "rejected_because" not in candidate:
            off = candidate["lattice_vs_image"]["centre_offset_median_px"] or 0.0
            if off <= CONFLICT_FRACTION * meas.pitch:
                entry.update(
                    {
                        "kind": "still_sidecar",
                        "values": candidate["values"],
                        "sources": candidate["sources"],
                        "coordinate_transform": candidate["transform"],
                        "orientation_check": candidate["orientation_check"],
                        "uncertainty": f"still settings not proven to hold during the "
                        f"video; median centre offset vs image {off:.1f} px",
                    }
                )
            else:
                crop = float(candidate["values"]["mla"]["crop_scale"])
                entry.update(
                    {
                        "kind": "still_sidecar_adjusted",
                        "values": {"lattice_native": meas_d, "crop_scale": crop},
                        "sources": [
                            s for s in candidate["sources"] if s["field"].endswith("crop_scale")
                        ]
                        + [
                            {
                                "path": "image_evidence.measured_lattice",
                                "field": "lattice_native",
                                "value": "fitted",
                            }
                        ],
                        "coordinate_transform": "lattice measured directly in native "
                        "sensor pixels; "
                        "crop_scale (box side / pitch) from the still sidecar",
                        "orientation_check": candidate["orientation_check"],
                        "rejected_candidate": {
                            "values": candidate["values"],
                            "lattice_vs_image": candidate["lattice_vs_image"],
                            "why": f"median lenslet-centre offset {off:.1f} px > "
                            f"{CONFLICT_FRACTION:.0%} of pitch: visibly "
                            f"wrong overlay",
                        },
                        "uncertainty": "lattice residual median "
                        f"{fit['residual_median_px']:.1f} px "
                        f"(content-biased centroids); crop scale assumed unchanged "
                        f"since the still",
                    }
                )
        else:
            prof = aperture_profile(mean, meas, APERTURE_LEVEL)
            crop = round(float(prof["crop_scale_equivalent"]), 3)
            entry.update(
                {
                    "kind": "image_estimate",
                    "values": {"lattice_native": meas_d, "crop_scale": crop},
                    "sources": [
                        {"path": "image_evidence", "field": "measured_lattice", "value": "fitted"},
                        {
                            "path": "image_evidence",
                            "field": "aperture_inscribed_square",
                            "value": prof["inscribed_side_px"],
                        },
                    ],
                    "coordinate_transform": "none: measured in native sensor pixels",
                    "uncertainty": f"manual-equivalent estimate from this camera's imagery only; "
                    f"crop = largest centred square with border mean >= "
                    f"{APERTURE_LEVEL} of the aligned-average micro-image peak",
                    "rejected_candidate": candidate,
                }
            )
        boxes = (
            boxes_from_lattice(meas, entry["values"]["crop_scale"], W, H)
            if "lattice_native" in entry["values"]
            else None
        )
        entry["expected_boxes"] = len(boxes) if boxes is not None else None
        entries.append(entry)
        report.append(f"{sid}/{cam}: {entry['kind']}")
    doc = {
        "schema_version": 1,
        "policy": "architecture section 13 TEMPORARY pilot exception; "
        "development_only; never carried into new recordings",
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "note": reviewer_note,
        "stills_named": {c: [str(p) for p in v] for c, v in stills.items()},
        "stills_inspected": {
            c: [{k: v for k, v in s.items() if k != "meta"} for s in ss]
            for c, ss in still_info.items()
        },
        "entries": entries,
    }
    return {"doc": doc, "report": report}


def write(
    ctx: RunContext, stills: dict[str, list[Path]], out: Path, force: bool = False, note: str = ""
) -> dict[str, Any]:
    out = Path(out)
    if out.exists() and not force:
        raise FileExistsError(f"{out} exists (it may have been reviewed). Use --force to rebuild.")
    res = build(ctx, stills, note)
    write_json(out, res["doc"])
    return res
