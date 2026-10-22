"""Stage C1: candidate checker corners and local grids inside each retained ROI.

Detection is kept separate from identity: a saddle here has native (u, v),
an uncertainty and a *local* grid index, never a board coordinate.

Per ROI box of a view:

1. **Signal classes.** `empty` if the illuminated aperture covers too little
   of the box, `insufficient_signal` if its contrast is within noise.
2. **Multiscale saddles** on a locally contrast-normalised copy:
   S = sigma^4 (Ixy^2 - Ixx Iyy) at each configured sigma, local maxima above
   both an absolute and a relative (to the strongest saddle in this box)
   threshold. A candidate must be supported at >= `min_scales` scales.
3. **Spurious-corner guards.** The edge of the bright micro-image (board
   border against background, or vignetting fall-off) produces saddle-like
   T/L-junction responses. Every refined candidate must pass an X-junction
   test: on circles of radius 0.3/0.45/0.6 corner spacings, the intensity
   profile must be dominated by its 2nd angular harmonic (two bright, two
   dark sectors); edge junctions put their power in the 1st/3rd. Refinement
   support must stay inside the box. (Two stricter rules were tried and
   rejected on pilot data: aperture erosion removed the board's genuine outer
   corners, one square from the board edge; counting exactly four sign
   changes failed under blur and noise.)
4. **Refinement** with a local Hessian saddle model on the dark-corrected
   data (not the contrast-normalised copy): the saddle strength
   sigma^4 (Ixy^2 - Ixx Iyy) is computed from Gaussian second derivatives
   at the candidate's strongest scale whose 2.5-sigma support fits inside
   the box (smaller scales near the border; none fits -> rejected), and its
   peak located to sub-pixel
   precision by a quadratic fit over 3x3 samples. Second derivatives cancel
   a linear illumination gradient, which matters inside vignetted
   micro-images. Rejected if the peak is not resolved or if it moves more
   than `max_refine_shift_px` from the detection. (Tried and rejected on pilot
   data: `cornerSubPix`, which wandered 2-4 px off clear corners under this
   blur, and a quadratic intensity-surface saddle, which the vignetting
   gradient pulled away from the corner.)
5. **Uncertainty**: Forstner covariance sigma_n^2 (sum g g^T)^-1 over the
   refinement window, inflated by the cross-scale position spread. Blurred
   but localisable corners are kept with larger covariance.
6. **Local grid.** Two lattice directions from near-neighbour vectors,
   integer (i, j) per corner, then checks that reject false corners:
   off-grid residual, duplicate claims, checker parity (the sign of Ixy
   alternates between neighbouring true corners) and the board extent
   (more lines than the board has: the weakest outer line is removed only if
   decisively weaker, otherwise the component is ambiguous).

Every rejected candidate is kept with its reason.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy import ndimage as ndi

from .contracts import RoiBox


@dataclass
class Candidate:
    u: float  # native px
    v: float
    score: float
    spread_px: float
    scales: int
    best_sigma: float = 0.0
    refine_sigma: float = 0.0
    parity: int = 0
    cov: tuple[float, float, float] | None = None
    i: int | None = None
    j: int | None = None
    status: str = "candidate"
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            k: getattr(self, k)
            for k in (
                "u",
                "v",
                "score",
                "spread_px",
                "scales",
                "parity",
                "cov",
                "i",
                "j",
                "status",
                "reason",
            )
        }


@dataclass
class TileResult:
    lenslet_id: str
    roi_class: str
    reason: str = ""
    candidates: list[Candidate] = field(default_factory=list)
    grid: dict[str, Any] | None = None  # basis, origin, extent of accepted local grid
    snr: float = 0.0
    aperture_fraction: float = 0.0

    def accepted(self) -> list[Candidate]:
        return [c for c in self.candidates if c.status == "grid"]


def _normalise(t: np.ndarray, s: float = 6.0) -> np.ndarray:
    m = ndi.gaussian_filter(t, s)
    d = t - m
    sd = np.sqrt(ndi.gaussian_filter(d * d, s))
    return d / (sd + 1e-6 + 0.05 * float(np.median(sd)))


def _saddle(n: np.ndarray, sigma: float) -> tuple[np.ndarray, np.ndarray]:
    ixx = ndi.gaussian_filter(n, sigma, order=(0, 2))
    iyy = ndi.gaussian_filter(n, sigma, order=(2, 0))
    ixy = ndi.gaussian_filter(n, sigma, order=(1, 1))
    return (ixy * ixy - ixx * iyy) * sigma**4, ixy


def detect_tile(
    img: np.ndarray,
    box: RoiBox,
    valid: np.ndarray,
    noise: float,
    spec,
    board_inner: tuple[int, int] | None,
) -> TileResult:
    t = img[box.v0 : box.v1, box.u0 : box.u1].astype(np.float64)
    vmask = valid[box.v0 : box.v1, box.u0 : box.u1]
    h, w = t.shape
    env = ndi.gaussian_filter(t, 5.0)
    peak = float(np.percentile(env[vmask], 99)) if vmask.any() else 0.0
    aperture = (env >= spec.aperture_fraction * peak) & vmask if peak > 0 else np.zeros_like(vmask)
    frac = float(aperture.mean())
    res = TileResult(box.lenslet_id, "empty", aperture_fraction=frac)
    if frac < 0.15 or peak <= 0:
        res.reason = f"illuminated aperture covers {frac:.0%} of the box"
        return res
    lo, hi = np.percentile(t[aperture], [5, 99])
    res.snr = float((hi - lo) / max(noise, 1e-6))
    if res.snr < 8.0:
        res.roi_class = "insufficient_signal"
        res.reason = f"aperture contrast {res.snr:.1f} x noise"
        return res

    n = _normalise(t)
    inner = aperture.copy()
    margin = spec.refine_window + 1
    inner[:margin] = inner[-margin:] = False
    inner[:, :margin] = inner[:, -margin:] = False
    per_scale = []
    ixy_mid = None
    for k, s in enumerate(spec.sigmas):
        S, ixy = _saddle(n, s)
        if k == len(spec.sigmas) // 2:
            ixy_mid = ixy
        ref = float(S[aperture].max()) if aperture.any() else 0.0
        thr = max(spec.abs_threshold, spec.rel_threshold * ref)
        mx = ndi.maximum_filter(S, size=int(2 * s + 3))
        pk = np.argwhere((mx == S) & (thr < S) & aperture)
        per_scale.append([(float(x), float(y), float(S[y, x])) for y, x in pk])
    # Cross-scale support: cluster within 2 px.
    allp = [(x, y, sc, k) for k, pts in enumerate(per_scale) for x, y, sc in pts]
    used = [False] * len(allp)
    clusters = []
    for a, (x, y, _sc, k) in enumerate(allp):
        if used[a]:
            continue
        mem = [a]
        used[a] = True
        for b in range(a + 1, len(allp)):
            if (
                not used[b]
                and allp[b][3] != k
                and np.hypot(allp[b][0] - x, allp[b][1] - y) <= 2.0
                and allp[b][3] not in {allp[m][3] for m in mem}
            ):
                mem.append(b)
                used[b] = True
        clusters.append(mem)
    cands: list[Candidate] = []
    for mem in clusters:
        xs = np.array([allp[m][0] for m in mem])
        ys = np.array([allp[m][1] for m in mem])
        best = max(mem, key=lambda m: allp[m][2])
        sc = float(allp[best][2])
        c = Candidate(
            float(xs.mean()),
            float(ys.mean()),
            sc,
            float(np.hypot(xs.std(), ys.std())),
            len(mem),
            best_sigma=float(spec.sigmas[allp[best][3]]),
        )
        xi, yi = int(round(c.u)), int(round(c.v))
        if c.scales < spec.min_scales:
            c.status, c.reason = "rejected", f"supported at {c.scales} scale(s) < {spec.min_scales}"
        elif not inner[yi, xi]:
            c.status, c.reason = (
                "rejected",
                (
                    "outside the illuminated aperture or too close to "
                    "the box border for refinement support"
                ),
            )
        cands.append(c)

    # Refinement on minimally processed data.
    live = [c for c in cands if c.status == "candidate"]
    if live:
        ws = int(spec.refine_window)
        t1 = ndi.gaussian_filter(t, 1.0)
        gy, gx = np.gradient(t1)
        P = np.array([[c.u, c.v] for c in live])
        if len(P) > 1:
            D = np.linalg.norm(P[None] - P[:, None], axis=2)
            D[D == 0] = np.inf
            spacing = float(np.median(D.min(1)))
        else:
            spacing = 10.0
        S_raw = {sg: _saddle(t, sg)[0] for sg in spec.sigmas}
        for c in live:
            # Support stays inside the ROI: use the strongest scale whose
            # 2.5-sigma footprint fits between the corner and the box border,
            # never a Gaussian that reaches past it (the boundary would bias
            # the peak). No scale fits -> rejected, not extrapolated.
            room = min(c.u, c.v, w - 1 - c.u, h - 1 - c.v)
            fits = [sg for sg in spec.sigmas if 2.5 * sg + 1 <= room]
            if not fits:
                c.status, c.reason = "rejected", (f"refinement support outside ROI: {room:.1f} px "
                                                  f"to the box border")
                continue
            sg = c.best_sigma if c.best_sigma in fits else max(fits)
            c.refine_sigma = sg
            x, y, why = hessian_refine(S_raw[sg], c.u, c.v)
            if why:
                c.status, c.reason = "rejected", why
                continue
            shift = float(np.hypot(x - c.u, y - c.v))
            if shift > spec.max_refine_shift_px:
                c.status, c.reason = "rejected", f"refinement moved {shift:.2f} px (unstable)"
                continue
            if not (ws <= x < w - ws - 1 and ws <= y < h - ws - 1):
                c.status, c.reason = "rejected", "refinement support outside ROI"
                continue
            ok, why = x_junction(t1, float(x), float(y), spacing)
            if not ok:
                c.status, c.reason = "rejected", why
                continue
            c.u, c.v = float(x), float(y)
            y0, y1, x0, x1 = int(y) - ws, int(y) + ws + 1, int(x) - ws, int(x) + ws + 1
            gxw, gyw = gx[y0:y1, x0:x1], gy[y0:y1, x0:x1]
            M = np.array(
                [[np.sum(gxw * gxw), np.sum(gxw * gyw)], [np.sum(gxw * gyw), np.sum(gyw * gyw)]]
            )
            try:
                C = noise**2 * np.linalg.inv(M) + np.eye(2) * (c.spread_px**2 / max(c.scales, 1))
                c.cov = (float(C[0, 0]), float(C[0, 1]), float(C[1, 1]))
            except np.linalg.LinAlgError:
                c.cov = None
            if ixy_mid is not None:
                c.parity = 1 if ixy_mid[int(round(y)), int(round(x))] > 0 else -1
    res.candidates = cands
    _assemble_grid(res, spec, board_inner)
    for c in res.candidates:  # back to native coordinates
        c.u += box.u0
        c.v += box.v0
    if res.grid:
        res.grid["origin"] = [res.grid["origin"][0] + box.u0, res.grid["origin"][1] + box.v0]
    return res


def hessian_refine(
    S: np.ndarray,
    x: float,
    y: float,
    search: int = 2,
) -> tuple[float, float, str]:
    """Sub-pixel peak of the saddle-strength map S near (x, y)."""
    h, w = S.shape
    xi, yi = int(round(x)), int(round(y))
    y0, y1 = max(1, yi - search), min(h - 1, yi + search + 1)
    x0, x1 = max(1, xi - search), min(w - 1, xi + search + 1)
    if y1 <= y0 or x1 <= x0:
        return x, y, "refinement support outside ROI"
    win = S[y0:y1, x0:x1]
    j, i = np.unravel_index(int(np.argmax(win)), win.shape)
    py, px = y0 + j, x0 + i
    if not (1 <= px < w - 1 and 1 <= py < h - 1):
        return x, y, "refinement support outside ROI"
    if S[py, px] <= 0:
        return x, y, "no saddle response at this position on the corrected data"
    n = S[py - 1 : py + 2, px - 1 : px + 2]
    dx = 0.5 * (n[1, 2] - n[1, 0])
    dy = 0.5 * (n[2, 1] - n[0, 1])
    dxx = n[1, 2] - 2 * n[1, 1] + n[1, 0]
    dyy = n[2, 1] - 2 * n[1, 1] + n[0, 1]
    dxy = 0.25 * (n[2, 2] - n[2, 0] - n[0, 2] + n[0, 0])
    H = np.array([[dxx, dxy], [dxy, dyy]])
    if np.linalg.det(H) <= 0 or dxx >= 0:
        return x, y, "saddle-strength peak not resolved (flat or ridge)"
    off = -np.linalg.solve(H, np.array([dx, dy]))
    if np.hypot(*off) > 1.0:
        return x, y, "saddle-strength peak not resolved (sub-pixel offset > 1 px)"
    return float(px + off[0]), float(py + off[1]), ""


HARMONIC_MIN = 0.55


def x_junction(
    img: np.ndarray,
    x: float,
    y: float,
    spacing: float,
    n: int = 32,
) -> tuple[bool, str]:
    """Is (x, y) a checker X-junction rather than an edge T/L-junction?

    Max over radii of P2 / (P1 + P2 + P3), the share of angular power in the
    2nd harmonic of the intensity profile on a circle.
    """
    th = np.linspace(0, 2 * np.pi, n, endpoint=False)
    h, w = img.shape
    best = 0.0
    for frac in (0.3, 0.45, 0.6):
        r = float(np.clip(frac * spacing, 2.5, 9.0))
        xs, ys = x + r * np.cos(th), y + r * np.sin(th)
        if xs.min() < 0 or ys.min() < 0 or xs.max() > w - 1 or ys.max() > h - 1:
            continue
        sprof = ndi.map_coordinates(img, [ys, xs], order=1)
        F = np.abs(np.fft.rfft(sprof - sprof.mean())) ** 2
        best = max(best, float(F[2] / (F[1] + F[2] + F[3] + 1e-12)))
    if best < HARMONIC_MIN:
        return False, (
            f"not a checker X-junction: 2nd-harmonic share {best:.2f} < "
            f"{HARMONIC_MIN} (board edge or vignetting T/L-junction)"
        )
    return True, ""


def _directions(P: np.ndarray) -> tuple[np.ndarray, np.ndarray | None, float]:
    D = P[None] - P[:, None]
    L = np.linalg.norm(D, axis=2)
    L[L == 0] = np.inf
    d0 = float(np.median(L.min(1)))
    V = D[(0.7 * d0 < L) & (1.35 * d0 > L)]
    if len(V) == 0:
        return np.array([d0, 0.0]), None, d0
    ang = np.degrees(np.arctan2(V[:, 1], V[:, 0])) % 180.0
    hist, edges = np.histogram(ang, bins=36, range=(0, 180))
    a1 = edges[int(np.argmax(hist))] + 2.5

    def near(a: float, tol: float = 15.0) -> np.ndarray:
        d = np.abs(((ang - a) + 90) % 180 - 90)
        return d < tol

    def mean_vec(sel: np.ndarray, ref_angle: float) -> np.ndarray:
        r = np.array([np.cos(np.radians(ref_angle)), np.sin(np.radians(ref_angle))])
        W = V[sel]
        W = np.where((W @ r)[:, None] < 0, -W, W)
        return np.median(W, axis=0)

    e1 = mean_vec(near(a1), a1)
    rest = ~near(a1, 35.0)
    if rest.sum() < 2:
        return e1, None, d0
    h2, _ = np.histogram(ang[rest], bins=36, range=(0, 180))
    a2 = edges[int(np.argmax(h2))] + 2.5
    e2 = mean_vec(near(a2) & rest, a2)
    cross = abs(e1[0] * e2[1] - e1[1] * e2[0])
    if not np.all(np.isfinite(e2)) or cross < 0.3 * np.linalg.norm(e1) * np.linalg.norm(e2):
        return e1, None, d0
    return e1, e2, d0


def _assemble_grid(res: TileResult, spec, board_inner: tuple[int, int] | None) -> None:
    live = [c for c in res.candidates if c.status == "candidate"]
    if len(live) < 3:
        for c in live:
            c.status, c.reason = "rejected", "too few corners in this ROI to form a grid"
        res.roi_class = "edge_only" if live or res.candidates else "insufficient_signal"
        res.reason = f"{len(live)} grid-capable corner(s)"
        return
    P = np.array([[c.u, c.v] for c in live])
    e1, e2, d0 = _directions(P)
    if e2 is None:
        for c in live:
            c.status, c.reason = "rejected", "corners are collinear: no second grid direction"
        res.roi_class = "edge_only"
        res.reason = "single line of corners"
        return
    B = np.c_[e1, e2]
    p0 = P[np.argmin(np.linalg.norm(P - P.mean(0), axis=1))]
    try:
        for _ in range(4):
            ij = np.rint(np.linalg.solve(B, (P - p0).T).T)
            A = np.c_[np.ones(len(P)), ij]
            sol = np.linalg.lstsq(A, P, rcond=None)[0]
            resid = np.linalg.norm(A @ sol - P, axis=1)
            ok = resid < spec.grid_tolerance * d0
            if ok.sum() >= 3:
                sol = np.linalg.lstsq(A[ok], P[ok], rcond=None)[0]
            p0, B = sol[0], np.array([sol[1], sol[2]]).T
            if abs(np.linalg.det(B)) < 0.3 * d0 * d0:
                raise np.linalg.LinAlgError("degenerate basis")
        ij = np.rint(np.linalg.solve(B, (P - p0).T).T).astype(int)
    except np.linalg.LinAlgError:
        for c in live:
            c.status, c.reason = "rejected", "grid basis degenerate: corners on one line"
        res.roi_class = "edge_only"
        res.reason = "degenerate grid"
        return
    resid = np.linalg.norm(p0 + ij @ B.T - P, axis=1)
    keys: dict[tuple[int, int], list[int]] = {}
    for k, c in enumerate(live):
        if resid[k] >= spec.grid_tolerance * d0:
            c.status, c.reason = "rejected", f"off grid by {resid[k]:.1f} px"
            continue
        c.i, c.j = int(ij[k, 0]), int(ij[k, 1])
        keys.setdefault((c.i, c.j), []).append(k)
    for _key, ks in keys.items():
        if len(ks) > 1:
            for k in ks:
                live[k].status, live[k].reason = "rejected", "duplicate claim on one grid node"
    grid = [c for c in live if c.status == "candidate"]
    # checker parity: sign(Ixy) alternates with (i + j)
    if grid:
        sig = np.array([c.parity * (-1) ** ((c.i + c.j) % 2) for c in grid])
        major = 1 if (sig > 0).sum() >= (sig < 0).sum() else -1
        for c, s in zip(grid, sig, strict=True):
            if s != major:
                c.status, c.reason = "rejected", "checker parity inconsistent with neighbours"
        grid = [c for c in grid if c.status == "candidate"]
    # board extent
    extent_note = ""
    if board_inner and grid:
        nmax, nmin = max(board_inner), min(board_inner)
        while True:
            ii = np.array([c.i for c in grid])
            jj = np.array([c.j for c in grid])
            si, sj = ii.max() - ii.min() + 1, jj.max() - jj.min() + 1
            fits = (si <= nmax and sj <= nmin) or (si <= nmin and sj <= nmax)
            if fits:
                break
            lines = []
            if si > nmin:
                lines += [("i", ii.min()), ("i", ii.max())]
            if sj > nmin:
                lines += [("j", jj.min()), ("j", jj.max())]
            scores = {
                ln: np.mean([c.score for c in grid if getattr(c, ln[0]) == ln[1]]) for ln in lines
            }
            weakest = min(scores, key=scores.get)
            rest = [c.score for c in grid if getattr(c, weakest[0]) != weakest[1]]
            if rest and scores[weakest] < 0.5 * float(np.median(rest)):
                for c in grid:
                    if getattr(c, weakest[0]) == weakest[1]:
                        c.status, c.reason = (
                            "rejected",
                            (
                                "outside the board extent: weak outer "
                                "line beyond the board's corner count"
                            ),
                        )
                grid = [c for c in grid if c.status == "candidate"]
            else:
                extent_note = (
                    f"grid spans {si}x{sj} nodes, more than the {nmax}x{nmin} board, "
                    f"with no decisively weaker outer line"
                )
                break
    if len(grid) < 3:
        for c in grid:
            c.status, c.reason = "rejected", "fewer than 3 corners survived grid checks"
        res.roi_class = "edge_only"
        res.reason = "fewer than 3 corners survived grid checks"
        res.grid = None
        return
    for c in grid:
        c.status = "grid"
    ii = np.array([c.i for c in grid])
    jj = np.array([c.j for c in grid])
    res.grid = {
        "origin": [float(p0[0]), float(p0[1])],
        "e_i": B[:, 0].tolist(),
        "e_j": B[:, 1].tolist(),
        "spacing_px": d0,
        "i_range": [int(ii.min()), int(ii.max())],
        "j_range": [int(jj.min()), int(jj.max())],
        "n": len(grid),
        "extent_conflict": extent_note,
    }
    res.roi_class = "ambiguous" if extent_note else "unanchored"
    res.reason = extent_note or "local grid assembled; board identity not yet established"


def detect_view(
    img: np.ndarray,
    boxes: list[RoiBox],
    valid: np.ndarray,
    noise: float,
    spec,
    board_inner: tuple[int, int] | None,
) -> list[TileResult]:
    return [detect_tile(img, b, valid, noise, spec, board_inner) for b in boxes]
