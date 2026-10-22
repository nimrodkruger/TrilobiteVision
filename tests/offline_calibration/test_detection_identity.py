"""Detector and identity rules against synthetic ground truth."""

from __future__ import annotations

import numpy as np
import pytest

from trilobite.offline_calibration.association import assign_view
from trilobite.offline_calibration.config import DetectionSpec
from trilobite.offline_calibration.contracts import InputError, RoiBox
from trilobite.offline_calibration.detection import detect_tile
from trilobite.offline_calibration.targets import confirm, make_board

BOARD = confirm(make_board("b", (6, 4), (5, 3), (30.0, 30.0), ["r"], {"source": "test"}),
                "test", "test")
SPEC = DetectionSpec()
VIEW = {"view_id": "s/left/f1", "camera_id": "left", "session_id": "s"}


def _tile(img, lid="L+00+00", u0=0, v0=0):
    h, w = img.shape
    box = RoiBox(lid, 0, 0, u0, u0 + w, v0, v0 + h, u0 + w / 2, v0 + h / 2)
    full = np.zeros((v0 + h, u0 + w), np.float32)
    full[v0:, u0:] = img
    valid = np.zeros_like(full, bool)
    valid[v0:, u0:] = True
    return detect_tile(full, box, valid, 40.0, SPEC, (5, 3))


def test_blurred_vignetted_full_board_is_found_with_no_extra_corners(patch):
    img, truth = patch(noise=40.0)
    res = _tile(img)
    got = res.accepted()
    assert len(got) == 15, [c.reason for c in res.candidates if c.status == "rejected"][:10]
    P = np.array([[c.u, c.v] for c in got])
    for uv in truth.values():
        assert np.min(np.linalg.norm(P - uv, axis=1)) < 0.6
    # every accepted corner corresponds to a real one: nothing extra
    T = np.array(list(truth.values()))
    assert all(np.min(np.linalg.norm(T - p, axis=1)) < 0.6 for p in P)


def test_board_edge_junctions_are_rejected_not_reported(patch):
    img, truth = patch(noise=30.0)
    res = _tile(img)
    T = np.array(list(truth.values()))
    for c in res.candidates:
        if np.min(np.linalg.norm(T - [c.u, c.v], axis=1)) > 2.0:
            assert c.status == "rejected", (c.u, c.v, c.reason)


def test_full_extent_patch_gets_board_ids_in_native_coordinates(patch):
    img, truth = patch(noise=30.0)
    res = _tile(img, u0=100, v0=50)
    obs, summ = assign_view(VIEW, [res], BOARD)
    acc = [o for o in obs if o.status == "accepted"]
    assert len(acc) == 15 and summ["convention"] is not None
    for o in acc:
        I, J = (int(x) for x in o.feature[1:].split("J"))  # noqa: E741
        u, v = truth[(I, J)]
        assert abs(o.u - (u + 100)) < 0.6 and abs(o.v - (v + 50)) < 0.6
        assert o.x_mm == I * 30.0 and o.y_mm == J * 30.0


def test_symmetric_board_labelling_is_consistent_across_tiles_of_a_view(patch):
    a, _ = patch(seed=1, noise=20.0, angle_deg=3.0)
    b, _ = patch(seed=2, noise=20.0, angle_deg=-2.0, origin=(2.0, 12.0))
    r1, r2 = _tile(a, "L+00+00"), _tile(b, "L+01+00")
    obs, _ = assign_view(VIEW, [r1, r2], BOARD)
    first = {}
    for o in obs:
        if o.status == "accepted":
            first.setdefault(o.lenslet_id, {})[o.feature] = o.u - (0 if o.lenslet_id == "L+00+00" else 0)
    # I increases toward +u in both tiles (same convention)
    for lid in first:
        assert first[lid]["I4J1"] > first[lid]["I0J1"]


def test_partial_patch_with_several_placements_stays_ambiguous(patch):
    img, _ = patch(origin=(-23.0, 13.0), noise=20.0)     # two corner columns off the box
    res = _tile(img)
    obs, _ = assign_view(VIEW, [res], BOARD)
    assert not any(o.status == "accepted" for o in obs)
    amb = [o for o in obs if o.status == "ambiguous"]
    assert amb and all("possible board placements" in o.reason for o in amb)


def test_manual_anchor_outside_the_board_is_rejected(patch):
    img, _ = patch(origin=(-23.0, 13.0), noise=20.0)
    res = _tile(img)
    i0 = min(c.i for c in res.accepted())
    j0 = min(c.j for c in res.accepted())
    bad = {("s/left/f1", "L+00+00"): {"local_ij": [i0, j0], "board_IJ": [4, 0],
                                     "I_along": "i", "J_along": "j", "by": "tester"}}
    obs, _ = assign_view(VIEW, [res], BOARD, manual=bad)
    assert not any(o.status == "accepted" for o in obs)
    ncols = max(c.i for c in res.accepted()) - i0 + 1
    good = {("s/left/f1", "L+00+00"): {"local_ij": [i0, j0], "board_IJ": [5 - ncols, 0],
                                      "I_along": "i", "J_along": "j", "by": "tester"}}
    obs, _ = assign_view(VIEW, [res], BOARD, manual=good)
    assert any(o.status == "accepted" and "manual anchor by tester" in o.reason for o in obs)


def test_square_count_and_inner_corner_confusion_is_refused():
    with pytest.raises(InputError, match="inner corners"):
        make_board("b", (6, 4), (6, 4), (30.0, 30.0), [], {})


def test_board_symmetry_is_derived_from_square_parity():
    assert make_board("b", (6, 4), (5, 3), (30, 30), [], {})["symmetric_180"]
    assert not make_board("b", (7, 4), (6, 3), (30, 30), [], {})["symmetric_180"]


def test_edited_target_is_no_longer_confirmed(tmp_path):
    from trilobite.offline_calibration.targets import load_board, save_board
    b = dict(BOARD)
    b["fingerprint"] = "edited"
    save_board(tmp_path / "t.json", b)
    with pytest.raises(InputError, match="not confirmed"):
        load_board(tmp_path / "t.json")
