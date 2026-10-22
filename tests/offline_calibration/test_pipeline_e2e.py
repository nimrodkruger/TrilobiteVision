"""End to end on a small synthetic native recording written by the real chunk writer.

Covers: metadata admission from the recording's own journal, holds and
moving frames, identified observations with correct board IDs, galleries for
all three checkpoints, resume skipping verified stages, selective
invalidation, stale review decisions and the immutable split.
"""

from __future__ import annotations

import json
import time

import numpy as np
import yaml

from trilobite.offline_calibration import review
from trilobite.offline_calibration.artifacts import load_stage, read_json, sqlite_db
from trilobite.offline_calibration.contracts import EXIT_AWAITING_REVIEW
from trilobite.offline_calibration.pipeline import open_run, run
from trilobite.offline_calibration.targets import confirm, make_board, save_board
from trilobite.optics.mla import MLAGeometry
from trilobite.recording.buffer import FrameMeta
from trilobite.recording.chunks import ChunkWriter, Journal

W, H, PITCH, CROP = 360, 240, 60.0, 0.8


def _write_recording(root, render_patch):
    rec = root / "rec_A"
    geom = MLAGeometry(W, H, PITCH)
    side = geom.crop_side(CROP)
    rng = np.random.default_rng(5)
    writer = ChunkWriter(rec / "left", "left", (H, W), np.uint16, chunk_frames=16)
    t0 = 100.0
    shift = 0.0
    for n in range(34):
        img = np.full((H, W), 3840.0) + rng.normal(0, 15, (H, W))
        if n >= 6:
            if n >= 24:
                shift += 2.0                       # moving segment
            patch, _ = render_patch(size=side, square=8.0, origin=(0.0 + shift, 8.0),
                                    blur=1.3, vignette=False, contrast=6000.0, seed=n)
            for i, j in geom.whole_indices(CROP, derotate=False):
                x0, y0 = geom.crop_origin(i, j, CROP)
                img[y0:y0 + side, x0:x0 + side] += patch
        meta = FrameMeta(seq=500 + n, t_mono=t0 + 0.05 * n, t_wall=1e9 + 0.05 * n,
                         sensor_timestamp=int((t0 + 0.05 * n) * 1e9), validity="science")
        writer.write_frame(np.clip(img, 0, 65535).astype(np.uint16), meta)
    writer.close()
    mla = {"pitch_px": PITCH, "rotation_deg": 0.0, "offset_x": 0.0, "offset_y": 0.0,
           "crop_scale": CROP, "reference_width": W, "reference_height": H,
           "reference_rotate_deg": 0, "reference_flip_horizontal": False,
           "reference_flip_vertical": False}
    Journal(rec, {"schema": 1, "kind": "continuous", "complete": True, "duration_s": 1.7,
                  "plan": {"fps": 20.0, "pixels_oriented": False,
                           "orientation": {"left": {"rotate_deg": 0}}},
                  "heads": {"left": {**writer.summary(), "mla": mla}}}).write()
    return rec


def _manifest(root, rec, **analysis):
    board = confirm(make_board("syn", (6, 4), (5, 3), (25.0, 25.0), ["A"],
                               {"source": "synthetic"}), "test", "test")
    save_board(root / "board.json", board)
    doc = {"schema_version": 1, "dataset_id": "synthetic",
           "target": {"geometry_file": "board.json"},
           "sessions": [{"id": "A", "path": str(rec), "role": "target",
                         "calibration_group": "g"}],
           "analysis": {"random_seed": 3, **analysis}}
    p = root / "dataset.yaml"
    p.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return p


def test_synthetic_recording_runs_end_to_end_and_resumes(tmp_path, patch):
    rec = _write_recording(tmp_path, patch)
    manifest = _manifest(tmp_path, rec)
    out = tmp_path / "run"
    assert run(manifest, out, batch=True, quiet=True) == EXIT_AWAITING_REVIEW

    roi = read_json(out / "lattice" / "A" / "left" / "roi.json")
    assert roi["status"] == "frozen" and roi["provenance"]["kind"] == "recording_metadata"
    assert roi["provenance"]["sources"]["crop_scale"].startswith("recording.json:heads.left.mla")
    seg = read_json(out / "segments.json")["heads"]["A/left"]
    assert seg["counts"]["dark"] == 6 and seg["holds"]
    with sqlite_db(out / "observations.sqlite") as con:
        acc = con.execute("SELECT feature, u, v, lenslet_id FROM observations WHERE "
                          "status='accepted'").fetchall()
    assert len(acc) > 100
    assert {f for f, *_ in acc} <= {f"I{i}J{j}" for i in range(5) for j in range(3)}
    for cp in review.CHECKPOINTS:
        assert (out / "reviews" / cp / "index.html").exists()
    run_json = read_json(out / "run.json")
    assert run_json["status"] == "awaiting_review"

    # resume: everything verified, nothing recomputed
    t = time.time()
    assert run(manifest, out, batch=True, quiet=True) == EXIT_AWAITING_REVIEW
    assert read_json(out / "run.json")["ran"] == []
    assert time.time() - t < 30

    # approve features, then change a detection setting: only features onward re-run
    ctx = open_run(out)
    review.decide(ctx, "features", "approved", "tester", "synthetic")
    assert review.decision_state(ctx, "features")["state"] == "approved"
    inv_fp = load_stage(out, "inventory")["fingerprint"]
    split_before = read_json(out / "split.json")["fingerprint"]
    manifest = _manifest(tmp_path, rec, detection={"rel_threshold": 0.3})
    run(manifest, out, batch=True, quiet=True)
    rj = read_json(out / "run.json")
    assert "inventory" not in rj["ran"] and "features" in rj["ran"]
    assert load_stage(out, "inventory")["fingerprint"] == inv_fp
    assert review.decision_state(open_run(out), "features")["state"] == "stale"
    assert read_json(out / "split.json")["fingerprint"] == split_before   # immutable


def test_recording_without_crop_metadata_gets_no_roi(tmp_path, patch):
    rec = _write_recording(tmp_path, patch)
    j = json.loads((rec / "recording.json").read_text())
    del j["heads"]["left"]["mla"]["crop_scale"]
    (rec / "recording.json").write_text(json.dumps(j))
    manifest = _manifest(tmp_path, rec)
    status = run(manifest, tmp_path / "run", batch=True, quiet=True)
    assert status == 2                                   # input error, actionable
    err = read_json(tmp_path / "run" / "run.json")["status_detail"]
    assert "crop_scale" in err and "No default crop scale" in err
