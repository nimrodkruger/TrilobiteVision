"""Synthetic fixtures for the offline calibration tests.

`render_patch` draws a checkerboard patch of known geometry, blurs it and
optionally vignettes it, so detector behaviour is tested against ground truth
rather than against itself.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pytest
from scipy import ndimage as ndi

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))


def render_patch(size: int = 74, square: float = 12.0, squares=(6, 4), origin=(1.0, 13.0),
                 angle_deg: float = 0.0, blur: float = 2.5, noise: float = 0.0,
                 vignette: bool = True, contrast: float = 4000.0, seed: int = 0):
    """Return (image, true inner corners {(I, J): (u, v)}) for a board patch.

    The board's top-left square corner sits at `origin`; inner corner (I, J)
    is at origin + (I+1, J+1) * square along the rotated axes. Pixels off the
    board are background (dark).
    """
    rng = np.random.default_rng(seed)
    ss = 4
    n = size * ss
    yy, xx = (np.mgrid[0:n, 0:n] + 0.5) / ss - 0.5
    t = math.radians(angle_deg)
    c, s = math.cos(t), math.sin(t)
    dx, dy = xx - origin[0], yy - origin[1]
    a = (dx * c + dy * s) / square
    b = (-dx * s + dy * c) / square
    on = (a >= 0) & (a < squares[0]) & (b >= 0) & (b < squares[1])
    white = ((np.floor(a) + np.floor(b)) % 2 == 1) & on
    hi = np.where(white, 1.0, np.where(on, 0.08, 0.0))
    img = hi.reshape(size, ss, size, ss).mean(axis=(1, 3))
    img = ndi.gaussian_filter(img, blur) * contrast
    if vignette:
        y, x = np.mgrid[0:size, 0:size]
        r2 = ((x - size / 2) ** 2 + (y - size / 2) ** 2) / (0.55 * size) ** 2
        img = img * np.clip(1 - 0.6 * r2, 0.15, 1)
    if noise:
        img = img + rng.normal(0, noise, img.shape)
    corners = {}
    for I in range(squares[0] - 1):  # noqa: E741
        for J in range(squares[1] - 1):
            au, bv = (I + 1) * square, (J + 1) * square
            corners[(I, J)] = (origin[0] + au * c - bv * s, origin[1] + au * s + bv * c)
    return img.astype(np.float32), corners


@pytest.fixture
def patch():
    return render_patch
