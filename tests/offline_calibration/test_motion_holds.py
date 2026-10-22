"""Motion measurement and hold segmentation."""

from __future__ import annotations

import cv2
import numpy as np
import pytest

from trilobite.offline_calibration.config import QualitySpec
from trilobite.offline_calibration.quality import tile_shift
from trilobite.offline_calibration.segmentation import segment_head


@pytest.mark.parametrize("s", [(0.0, 0.0), (0.3, 0.0), (0.0, -0.7), (2.5, 1.25)])
def test_tile_shift_recovers_known_subpixel_shifts(s):
    rng = np.random.default_rng(3)
    a = cv2.GaussianBlur(rng.random((120, 120)).astype(np.float32), (0, 0), 3)
    b = cv2.warpAffine(a, np.float32([[1, 0, s[0]], [0, 1, s[1]]]), (120, 120),
                       flags=cv2.INTER_CUBIC)
    du, dv, r = tile_shift(a[23:97, 23:97], b[23:97, 23:97])
    assert abs(du - s[0]) < 0.12 and abs(dv - s[1]) < 0.12 and r > 0.95


def _q(shifts, lit=True, gap_at=None):
    rows = []
    for n, s in enumerate(shifts):
        rows.append({"seq": 100 + n, "t_s": n * 0.05, "lit": int(lit), "signal_snr": 100.0,
                     "shift_u": None if n == 0 else s, "shift_v": None if n == 0 else 0.0,
                     "shift_px": None if n == 0 else abs(s), "corr_peak": None if n == 0 else 0.97,
                     "gap_before_s": None if n == 0 else (1.0 if n == gap_at else 0.05)})
    return rows


def test_slow_creep_is_split_into_drift_limited_holds():
    q = _q([0.1] * 40)                           # 0.1 px/frame: 4 px total
    out = segment_head(q, {r["seq"]: r["seq"] for r in q}, QualitySpec(), "s", "left", [])
    assert len(out["holds"]) >= 6
    assert all(h["max_drift_px"] <= 0.5 for h in out["holds"])


def test_holds_never_cross_a_recorded_gap():
    q = _q([0.0] * 30, gap_at=15)
    out = segment_head(q, {r["seq"]: r["seq"] for r in q}, QualitySpec(), "s", "left", [])
    assert len(out["sequences"]) == 2
    for h in out["holds"]:
        assert h["last_seq"] < 115 or h["first_seq"] >= 115


def test_moving_frames_are_not_holds():
    q = _q([3.0] * 20)
    out = segment_head(q, {r["seq"]: r["seq"] for r in q}, QualitySpec(), "s", "left", [])
    assert not out["holds"] and out["counts"]["moving"] == 19
