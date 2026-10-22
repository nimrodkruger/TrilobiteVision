"""Reader integrity, exact ROI box mapping and the metadata admission rule."""

from __future__ import annotations

import json

import numpy as np
import pytest

from trilobite.offline_calibration.contracts import MetadataError, RoiBox
from trilobite.offline_calibration.lattice import (
    Lattice,
    apply_affine,
    boxes_from_lattice,
    boxes_from_mla,
    check_ownership,
    fit_lattice,
    label_image,
    map_box,
    orient_image,
    orientation_affine,
)
from trilobite.offline_calibration.rois import find_mla_metadata
from trilobite.optics.mla import MLAGeometry
from trilobite.recording.chunks import npy_header
from trilobite.recording.reader import read_frame, validate_chunk


def _chunk(tmp_path, frames, shape=(6, 8), truncate_rows=0):
    npy = tmp_path / "rec_left_00000.npy"
    data = (np.arange(frames * shape[0] * shape[1]) % 1000).astype(np.uint16).reshape(
        frames, *shape)
    body = npy_header((frames, *shape), np.uint16) + data.tobytes()
    if truncate_rows:
        body = body[: len(body) - truncate_rows * shape[0] * shape[1] * 2 - 5]
    npy.write_bytes(body)
    index = {"shape": [frames, *shape], "dtype": "uint16",
             "frames": [{"seq": 10 + k} for k in range(frames)]}
    return npy, index, data


def test_intact_chunk_reconciles_and_reads_by_seek(tmp_path):
    npy, index, data = _chunk(tmp_path, 4)
    chk = validate_chunk(npy, index)
    assert chk.ok and chk.intact_rows == 4
    np.testing.assert_array_equal(read_frame(npy, 2, chk), data[2])


def test_truncated_chunk_reports_only_physically_complete_rows(tmp_path):
    npy, index, _ = _chunk(tmp_path, 5, truncate_rows=2)
    chk = validate_chunk(npy, index)
    assert not chk.ok
    assert any("truncated" in p for p in chk.problems)
    assert chk.intact_rows == 2            # 3rd row lost 5 bytes as well


def test_zero_byte_chunk_is_a_specific_error(tmp_path):
    npy = tmp_path / "x.npy"
    npy.write_bytes(b"")
    chk = validate_chunk(npy, {"frames": [{"seq": 1}]})
    assert chk.problems == ["zero-byte file"]


@pytest.mark.parametrize("rot,fh,fv", [(0, False, False), (90, False, False), (180, True, False),
                                       (270, False, True), (90, True, True)])
def test_orientation_affine_matches_the_pixel_transform(rot, fh, fv):
    native = np.arange(6 * 9).reshape(6, 9)
    A, (w, h) = orientation_affine(9, 6, rot, fh, fv)
    o = orient_image(native, rot, fh, fv)
    assert o.shape == (h, w)
    for v in range(6):
        for u in range(9):
            x, y = np.rint(apply_affine(A, [u, v])[0]).astype(int)
            assert o[y, x] == native[v, u]


def test_boxes_map_exactly_from_the_alignment_frame_to_native():
    params = {"pitch_px": 20.0, "rotation_deg": -2.0, "offset_x": 3.0, "offset_y": -4.0,
              "crop_scale": 0.7, "reference_width": 60, "reference_height": 90,
              "reference_rotate_deg": 90, "reference_flip_horizontal": False,
              "reference_flip_vertical": False}
    native = np.random.default_rng(1).integers(0, 999, (60, 90))
    oriented = orient_image(native, 90, False, False)
    geom = MLAGeometry(60, 90, 20.0, -2.0, 3.0, -4.0)
    _lat, boxes, _ = boxes_from_mla(params, 90, 60)
    ref_crops = sorted(geom.crop(oriented, i, j, 0.7).tobytes() for i, j in
                       geom.whole_indices(0.7, derotate=False))
    A, _ = orientation_affine(90, 60, 90, False, False)
    native_crops = sorted(orient_image(native[b.v0:b.v1, b.u0:b.u1], 90, False, False).tobytes()
                          for b in boxes)
    assert ref_crops == native_crops       # same pixels, box for box
    x0, x1, y0, y1 = map_box(np.linalg.inv(A), 5, 19, 7, 21)
    assert (x1 - x0, y1 - y0) == (14, 14)


def test_different_crop_scales_give_their_own_masks():
    lat = Lattice(np.array([50.0, 40.0]), np.array([20.0, 0.5]), np.array([-0.5, 20.0]))
    a = label_image(boxes_from_lattice(lat, 0.5, 100, 80), (80, 100)) >= 0
    b = label_image(boxes_from_lattice(lat, 0.7, 100, 80), (80, 100)) >= 0
    assert a.sum() < b.sum()
    assert not (a & ~b).any()


def test_overlapping_boxes_are_rejected_for_ambiguous_ownership():
    boxes = [RoiBox("L+00+00", 0, 0, 0, 10, 0, 10, 5, 5), RoiBox("L+01+00", 1, 0, 8, 18, 0, 10, 13, 5),
             RoiBox("L+00+01", 0, 1, 0, 10, 20, 30, 5, 25)]
    kept, problems = check_ownership(boxes)
    assert [b.lenslet_id for b in kept] == ["L+00+01"]
    assert problems


def test_missing_crop_metadata_is_an_error_not_a_default():
    journal = {"plan": {"orientation": {"left": {"rotate_deg": 0}}}, "heads": {"left": {}}}
    meta, missing, _ = find_mla_metadata(journal, "left")
    assert meta is None and "crop_scale" in missing


def test_one_cameras_metadata_is_never_applied_to_the_other():
    mla = {"pitch_px": 100, "crop_scale": 0.7}
    meta, missing, _ = find_mla_metadata({"heads": {"left": {"mla": mla}}}, "right")
    assert meta is None


def test_conflicting_snapshots_for_one_camera_fail():
    a = {"pitch_px": 100, "crop_scale": 0.7}
    b = {"pitch_px": 101, "crop_scale": 0.7}
    with pytest.raises(MetadataError):
        find_mla_metadata({"heads": {"left": {"mla": a}}, "plan": {"left": {"mla": b}}}, "left")


def test_lattice_fit_recovers_a_known_lattice():
    true = Lattice(np.array([700.0, 540.0]), np.array([105.0, -4.6]), np.array([4.8, 106.0]))
    pts = np.array([true.centre(i, j) for i in range(-6, 7) for j in range(-4, 5)])
    pts += np.random.default_rng(0).normal(0, 1.0, pts.shape)
    lat, fit = fit_lattice(pts[np.random.default_rng(1).permutation(len(pts))[:100]], (1088, 1456))
    assert np.allclose(lat.a, true.a, atol=0.5) and np.allclose(lat.b, true.b, atol=0.5)
    assert fit["residual_median_px"] < 2.0
    json.dumps(lat.as_dict())
