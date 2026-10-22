"""Lenslet lattice, retained ROI boxes, domain masks and lattice measurement.

Two ways a lattice reaches the pipeline:

1. **Recorded metadata** (`MLAParams`-style: pitch, rotation, offsets, crop
   scale, reference size and orientation). The boxes are built with the
   shared extraction semantics of `trilobite.optics.mla.MLAGeometry` in the
   frame the alignment was made in, then mapped into native sensor pixels by
   the exact integer dihedral transform. Boxes are never re-rounded in the
   native frame, so they are the boxes the operator saw.
2. **Image measurement** of micro-image centres (`fit_lattice_from_image`),
   used to check (1) and, under the explicit pilot policy only, as a recorded
   image-derived estimate where no credible metadata exists.

The lattice here is affine (origin + two basis vectors), a superset of the
single-pitch `MLAGeometry`; a measured lattice need not be exactly square.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy import ndimage as ndi

from ..optics.mla import MLAGeometry
from .contracts import RoiBox, lenslet_id

# ---------------------------------------------------------------------------
# Dihedral orientation transforms between native sensor and oriented frames
# ---------------------------------------------------------------------------


def orientation_affine(
    native_w: int, native_h: int, rotate_deg: int, flip_h: bool, flip_v: bool
) -> tuple[np.ndarray, tuple[int, int]]:
    """3x3 integer affine A with oriented = A @ (u, v, 1), and the oriented (w, h).

    Same order as acquisition: clockwise quarter turns first, then mirrors.
    One CW quarter turn of a W x H image: (x, y) -> (H-1-y, x), size -> H x W.
    """
    A = np.eye(3)
    w, h = int(native_w), int(native_h)
    for _ in range((int(rotate_deg) // 90) % 4):
        step = np.array([[0, -1, h - 1], [1, 0, 0], [0, 0, 1]], dtype=float)
        A = step @ A
        w, h = h, w
    if flip_h:
        A = np.array([[-1, 0, w - 1], [0, 1, 0], [0, 0, 1]], dtype=float) @ A
    if flip_v:
        A = np.array([[1, 0, 0], [0, -1, h - 1], [0, 0, 1]], dtype=float) @ A
    return A, (w, h)


def apply_affine(A: np.ndarray, pts: np.ndarray) -> np.ndarray:
    pts = np.atleast_2d(np.asarray(pts, dtype=float))
    return (A[:2, :2] @ pts.T).T + A[:2, 2]


def map_box(A: np.ndarray, x0: int, x1: int, y0: int, y1: int) -> tuple[int, int, int, int]:
    """Map a half-open integer box through an integer dihedral affine exactly."""
    c = apply_affine(A, np.array([[x0, y0], [x1 - 1, y1 - 1]], dtype=float))
    c = np.rint(c).astype(int)
    return (int(c[:, 0].min()), int(c[:, 0].max()) + 1, int(c[:, 1].min()), int(c[:, 1].max()) + 1)


def orient_image(native: np.ndarray, rotate_deg: int, flip_h: bool, flip_v: bool) -> np.ndarray:
    out = np.rot90(native, k=-((int(rotate_deg) // 90) % 4))
    if flip_h:
        out = out[:, ::-1]
    if flip_v:
        out = out[::-1, :]
    return out


# ---------------------------------------------------------------------------
# Affine lattice
# ---------------------------------------------------------------------------


@dataclass
class Lattice:
    """Micro-image centres c(i, j) = g + i*a + j*b in native pixels."""

    g: np.ndarray  # (2,) origin, native (u, v)
    a: np.ndarray  # (2,) basis, increasing i (mostly +u)
    b: np.ndarray  # (2,) basis, increasing j (mostly +v)

    def centre(self, i: float, j: float) -> np.ndarray:
        return self.g + i * self.a + j * self.b

    def to_index(self, pts: np.ndarray) -> np.ndarray:
        B = np.c_[self.a, self.b]
        return np.linalg.solve(B, (np.atleast_2d(pts) - self.g).T).T

    @property
    def pitch(self) -> float:
        return float(0.5 * (np.linalg.norm(self.a) + np.linalg.norm(self.b)))

    @property
    def rotation_deg(self) -> float:
        return float(math.degrees(math.atan2(self.a[1], self.a[0])))

    def as_dict(self) -> dict[str, Any]:
        return {
            "g": self.g.tolist(),
            "a": self.a.tolist(),
            "b": self.b.tolist(),
            "pitch_mean_px": self.pitch,
            "rotation_deg": self.rotation_deg,
            "pitch_a_px": float(np.linalg.norm(self.a)),
            "pitch_b_px": float(np.linalg.norm(self.b)),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Lattice:
        return cls(np.array(d["g"], float), np.array(d["a"], float), np.array(d["b"], float))


def native_basis(vectors: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    """From transformed basis vectors, choose a (most +u) and b (most +v)."""
    cand = [s * v for v in vectors for s in (1, -1)]
    a = max(cand, key=lambda v: v[0])
    b = max(cand, key=lambda v: v[1])
    return a, b


def boxes_from_mla(
    params: dict[str, Any],
    native_w: int,
    native_h: int,
) -> tuple[Lattice, list[RoiBox], dict[str, Any]]:
    """Boxes from recorded MLA parameters, built in the reference frame.

    `params` holds pitch_px, rotation_deg, offset_x, offset_y, crop_scale,
    reference_width, reference_height, reference_rotate_deg,
    reference_flip_horizontal, reference_flip_vertical.
    """
    rot = int(params.get("reference_rotate_deg") or 0)
    fh = bool(params.get("reference_flip_horizontal"))
    fv = bool(params.get("reference_flip_vertical"))
    A, (ow, oh) = orientation_affine(native_w, native_h, rot, fh, fv)
    ref_w, ref_h = int(params["reference_width"]), int(params["reference_height"])
    geom = MLAGeometry(
        width=ref_w,
        height=ref_h,
        pitch=float(params["pitch_px"]),
        rotation_deg=float(params["rotation_deg"]),
        offset_x=float(params["offset_x"]),
        offset_y=float(params["offset_y"]),
    )
    note: dict[str, Any] = {"reference_frame": [ref_w, ref_h], "oriented_frame": [ow, oh]}
    if (ref_w, ref_h) != (ow, oh):
        geom = geom.rescaled(ow, oh)  # isotropic only; raises otherwise
        note["rescaled"] = True
    scale = float(params["crop_scale"])
    Ainv = np.linalg.inv(A)
    g = apply_affine(Ainv, np.array(geom.origin))[0]
    (ux, uy), (vx, vy) = geom.basis
    lin = Ainv[:2, :2]
    a, b = native_basis([lin @ np.array([ux, uy]), lin @ np.array([vx, vy])])
    lat = Lattice(g, a, b)
    boxes: list[RoiBox] = []
    side = geom.crop_side(scale)
    for ir, jr in geom.whole_indices(scale, derotate=False):
        x0, y0 = geom.crop_origin(ir, jr, scale)
        u0, u1, v0, v1 = map_box(A_inv_int(Ainv), x0, x0 + side, y0, y0 + side)
        c = apply_affine(Ainv, np.array(geom.centre_of(ir, jr)))[0]
        ij = np.rint(lat.to_index(c)[0]).astype(int)
        boxes.append(
            RoiBox(
                lenslet_id(*ij), int(ij[0]), int(ij[1]), u0, u1, v0, v1, float(c[0]), float(c[1])
            )
        )
    note.update(
        {
            "box_side_px": side,
            "semantics": "trilobite.optics.mla crop_origin/crop_side, "
            "axis-aligned in the reference frame, mapped exactly to native",
        }
    )
    return lat, boxes, note


def A_inv_int(Ainv: np.ndarray) -> np.ndarray:
    return np.rint(Ainv)


def boxes_from_lattice(
    lat: Lattice,
    crop_scale: float,
    native_w: int,
    native_h: int,
) -> list[RoiBox]:
    """Boxes for an image-measured native lattice, same rounding as crop_origin."""
    side = max(1, int(round(lat.pitch * crop_scale)))
    corners = np.array(
        [[0, 0], [native_w - 1, 0], [0, native_h - 1], [native_w - 1, native_h - 1]], float
    )
    idx = lat.to_index(corners)
    lo, hi = np.floor(idx.min(0)) - 2, np.ceil(idx.max(0)) + 2
    out = []
    for i in range(int(lo[0]), int(hi[0]) + 1):
        for j in range(int(lo[1]), int(hi[1]) + 1):
            c = lat.centre(i, j)
            u0, v0 = int(round(c[0] - side / 2.0)), int(round(c[1] - side / 2.0))
            if u0 >= 0 and v0 >= 0 and u0 + side <= native_w and v0 + side <= native_h:
                out.append(
                    RoiBox(
                        lenslet_id(i, j),
                        i,
                        j,
                        u0,
                        u0 + side,
                        v0,
                        v0 + side,
                        float(c[0]),
                        float(c[1]),
                    )
                )
    return out


def check_ownership(boxes: list[RoiBox]) -> tuple[list[RoiBox], list[dict[str, Any]]]:
    """Reject boxes that overlap another (ambiguous lenslet ownership)."""
    bad: set[str] = set()
    problems = []
    for x in range(len(boxes)):
        p = boxes[x]
        for q in boxes[x + 1 :]:
            if p.u0 < q.u1 and q.u0 < p.u1 and p.v0 < q.v1 and q.v0 < p.v1:
                bad.update([p.lenslet_id, q.lenslet_id])
                problems.append(
                    {
                        "a": p.lenslet_id,
                        "b": q.lenslet_id,
                        "reason": "overlapping boxes: ambiguous lenslet ownership",
                    }
                )
    ids = [b.lenslet_id for b in boxes]
    for d in {i for i in ids if ids.count(i) > 1}:
        bad.add(d)
        problems.append({"a": d, "b": d, "reason": "duplicate lenslet index"})
    return [b for b in boxes if b.lenslet_id not in bad], problems


def label_image(boxes: list[RoiBox], shape: tuple[int, int]) -> np.ndarray:
    """int32 [v,u] map: index into `boxes`, -1 outside every retained box."""
    lab = np.full(shape, -1, np.int32)
    for k, b in enumerate(boxes):
        lab[b.v0 : b.v1, b.u0 : b.u1] = k
    return lab


# ---------------------------------------------------------------------------
# Measuring the lattice from imagery
# ---------------------------------------------------------------------------


def micro_image_centroids(img: np.ndarray, pitch_guess: float = 100.0) -> np.ndarray:
    """Intensity centroids of micro-images in a (mean) image. (N, 2) native u, v."""
    m = img.astype(np.float64) - np.percentile(img, 5)
    s = ndi.gaussian_filter(m, pitch_guess * 0.12)
    size = int(pitch_guess * 0.6) | 1
    mx = ndi.maximum_filter(s, size=size)
    pk = np.argwhere((s == mx) & (s > 0.25 * np.percentile(s, 99.5)))
    half = int(pitch_guess * 0.35)
    h, w = img.shape
    out = []
    for y, x in pk:
        y0, y1, x0, x1 = y - half, y + half + 1, x - half, x + half + 1
        if y0 < 0 or x0 < 0 or y1 > h or x1 > w:
            continue
        wgt = np.clip(m[y0:y1, x0:x1] - 0.3 * s[y, x], 0, None)
        if wgt.sum() <= 0:
            continue
        yy, xx = np.mgrid[y0:y1, x0:x1]
        out.append(((wgt * xx).sum() / wgt.sum(), (wgt * yy).sum() / wgt.sum()))
    return np.array(out, float).reshape(-1, 2)


def fit_lattice(
    points: np.ndarray, shape: tuple[int, int], init: Lattice | None = None, iterations: int = 6
) -> tuple[Lattice, dict[str, Any]]:
    """Least-squares affine lattice through centroids; robust to outliers."""
    P = np.asarray(points, float)
    if len(P) < 6:
        raise ValueError(f"only {len(P)} micro-image centroids; cannot fit a lattice")
    h, w = shape
    ctr = np.array([(w - 1) / 2.0, (h - 1) / 2.0])
    if init is None:
        # Basis from the medians of all near-neighbour difference vectors in
        # two direction clusters (near +u and near +v), not from one
        # neighbour pair: a single missing or spurious centroid must not set
        # the pitch.
        D = P[None, :, :] - P[:, None, :]
        L = np.linalg.norm(D, axis=2)
        L[L == 0] = np.inf
        nn = float(np.median(L.min(1)))
        sel = (0.7 * nn < L) & (1.35 * nn > L)
        V = D[sel]
        V = np.where((V[:, :1] < 0) | ((V[:, :1] == 0) & (V[:, 1:] < 0)), -V, V)
        ang = np.degrees(np.arctan2(V[:, 1], V[:, 0]))
        a = np.median(V[np.abs(ang) < 30], axis=0)
        Vb = np.where(V[:, 1:] < 0, -V, V)
        angb = np.degrees(np.arctan2(Vb[:, 1], Vb[:, 0]))
        b = np.median(Vb[np.abs(angb - 90) < 30], axis=0)
        g = P[np.argmin(np.linalg.norm(P - ctr, axis=1))]
        if not (np.all(np.isfinite(a)) and np.all(np.isfinite(b))):
            raise ValueError("no consistent near-neighbour directions among centroids")
    else:
        g, a, b = init.g.copy(), init.a.copy(), init.b.copy()
    keep = np.ones(len(P), bool)
    for _ in range(iterations):
        B = np.c_[a, b]
        ij = np.rint(np.linalg.solve(B, (P - g).T).T)
        A = np.c_[np.ones(len(P)), ij]
        sol = np.linalg.lstsq(A[keep], P[keep], rcond=None)[0]
        g, a, b = sol[0], sol[1], sol[2]
        r = np.linalg.norm(A @ sol - P, axis=1)
        keep = r < max(3.0 * np.median(r), 1.0)
    lat = Lattice(g, a, b)
    # Re-anchor the origin on the lattice point nearest the frame centre, so
    # lenslet (0,0) is central as in MLAGeometry.
    k = np.rint(lat.to_index(ctr)[0])
    lat = Lattice(lat.centre(*k), a, b)
    ij = np.rint(lat.to_index(P))
    r = np.linalg.norm(lat.g + ij[:, :1] * a + ij[:, 1:] * b - P, axis=1)
    return lat, {
        "centroids": int(len(P)),
        "inliers": int(keep.sum()),
        "residual_median_px": float(np.median(r)),
        "residual_p95_px": float(np.percentile(r, 95)),
        "note": "centroids of illuminated micro-images; content-weighted, so "
        "biased by scene structure at the px level",
    }


def aperture_profile(img: np.ndarray, lat: Lattice, level: float = 0.25) -> dict[str, Any]:
    """Aligned-average micro-image and its extent above `level` of its peak."""
    half = int(lat.pitch * 0.5)
    m = img.astype(np.float64) - np.percentile(img, 5)
    tiles = []
    h, w = img.shape
    for c in _centres_inside(lat, (h, w), half):
        x, y = int(round(c[0])), int(round(c[1]))
        tiles.append(m[y - half : y + half + 1, x - half : x + half + 1])
    if not tiles:
        return {"tiles": 0}
    T = np.mean(tiles, 0)
    T = T / T.max()
    # largest centred square whose border stays above `level`
    side = 1
    for r in range(1, half):
        ring = np.r_[
            T[half - r, half - r : half + r + 1],
            T[half + r, half - r : half + r + 1],
            T[half - r : half + r + 1, half - r],
            T[half - r : half + r + 1, half + r],
        ]
        if ring.mean() < level:
            break
        side = 2 * r + 1
    return {
        "tiles": len(tiles),
        "level": level,
        "inscribed_side_px": side,
        "crop_scale_equivalent": side / lat.pitch,
        "tile": T,
    }


def _centres_inside(lat: Lattice, shape: tuple[int, int], margin: int) -> list[np.ndarray]:
    h, w = shape
    out = []
    for i in range(-20, 21):
        for j in range(-20, 21):
            c = lat.centre(i, j)
            if margin <= c[0] < w - margin - 1 and margin <= c[1] < h - margin - 1:
                out.append(c)
    return out


def compare_lattices(lat_used: Lattice, lat_meas: Lattice, boxes: list[RoiBox]) -> dict[str, Any]:
    """Per-box offset between the used lattice centres and the measured ones."""
    d = []
    for b in boxes:
        c = np.array([b.centre_u, b.centre_v])
        k = np.rint(lat_meas.to_index(c)[0])
        d.append(np.linalg.norm(lat_meas.centre(*k) - c))
    d = np.array(d) if d else np.zeros(0)
    return {
        "boxes": len(boxes),
        "centre_offset_median_px": float(np.median(d)) if d.size else None,
        "centre_offset_max_px": float(d.max()) if d.size else None,
        "pitch_used_px": lat_used.pitch,
        "pitch_measured_px": lat_meas.pitch,
        "rotation_used_deg": lat_used.rotation_deg,
        "rotation_measured_deg": lat_meas.rotation_deg,
    }
