"""Board setup stage: physical target geometry, confirmed and versioned.

Required before any metric feature association (architecture section 12).
The target JSON separates *square* counts from *inner-corner* counts and
refuses a definition where they disagree (squares = inner corners + 1), the
commonest board-entry mistake. Image pixel spacing never determines physical
scale; unknown measurement precision stays null.

Board frame: inner corner (I, J) sits at (I * pitch_x_mm, J * pitch_y_mm, 0),
I = 0 .. inner_cols-1 along the long axis, J = 0 .. inner_rows-1.

A plain checkerboard with an even number of squares on both axes is
180-degree symmetric: no image can tell which printed corner is I=J=0. For
such boards the association stage labels each view under a stated
orientation convention; the board pose absorbs the choice, so this is not an
invented identity (see `association`).
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import numpy as np

from .artifacts import fingerprint, read_json, write_json
from .contracts import InputError

TARGET_SCHEMA = 1


def make_board(
    target_id: str,
    squares: tuple[int, int],
    inner: tuple[int, int],
    pitch_mm: tuple[float, float],
    recordings: list[str],
    provenance: dict[str, Any],
    uncertainty_mm: float | None = None,
    flatness_mm: float | None = None,
    printed_orientation: str | None = None,
) -> dict[str, Any]:
    sq_c, sq_r = (int(x) for x in squares)
    in_c, in_r = (int(x) for x in inner)
    if (sq_c - 1, sq_r - 1) != (in_c, in_r) and (sq_r - 1, sq_c - 1) != (in_c, in_r):
        raise InputError(
            f"board {target_id}: {sq_c}x{sq_r} squares has {sq_c - 1}x{sq_r - 1} inner corners, "
            f"but {in_c}x{in_r} inner corners were given. Inner corners are where four squares "
            f"meet; there is one fewer than squares along each axis."
        )
    if in_c < in_r:
        in_c, in_r = in_r, in_c
        sq_c, sq_r = max(sq_c, sq_r), min(sq_c, sq_r)
    if min(in_c, in_r) < 2:
        raise InputError("a board needs at least 2 inner corners on each axis")
    px, py = (float(x) for x in pitch_mm)
    if px <= 0 or py <= 0:
        raise InputError("square pitch must be positive and measured in mm")
    symmetric = (sq_c % 2 == 0 and sq_r % 2 == 0) or (sq_c % 2 == 1 and sq_r % 2 == 1)
    board = {
        "schema_version": TARGET_SCHEMA,
        "target_id": target_id,
        "type": "checkerboard",
        "squares": [sq_c, sq_r],
        "inner_corners": [in_c, in_r],
        "pitch_mm": [px, py],
        "units": "mm",
        "origin": "inner corner I=0, J=0; I along the long axis (inner_corners[0]), "
        "J along the short axis; z = 0 on the printed surface",
        "symmetric_180": bool(symmetric),
        "orientation_note": (
            "180-degree symmetric (even x even or odd x odd squares): printed "
            "orientation is not identifiable from imagery; association uses a "
            "per-view convention absorbed by the board pose"
        )
        if symmetric
        else "asymmetric: corner parity fixes the 180-degree choice",
        "printed_orientation": printed_orientation,
        "coded": None,
        "uncertainty": {
            "pitch_mm": uncertainty_mm,
            "flatness_mm": flatness_mm,
            "note": "unknown precision stays null; not inferred",
        },
        "recordings": recordings,
        "provenance": provenance,
    }
    board["fingerprint"] = fingerprint(
        {k: board[k] for k in ("squares", "inner_corners", "pitch_mm", "type")}
    )
    return board


def confirm(board: dict[str, Any], by: str, method: str, note: str = "") -> dict[str, Any]:
    board = dict(board)
    board["confirmation"] = {
        "by": by,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "method": method,
        "note": note,
        "fingerprint": board["fingerprint"],
    }
    return board


def board_points(board: dict[str, Any]) -> dict[tuple[int, int], np.ndarray]:
    nI, nJ = board["inner_corners"]
    px, py = board["pitch_mm"]
    return {(i, j): np.array([i * px, j * py, 0.0]) for i in range(nI) for j in range(nJ)}


def load_board(path: Path | None, require_confirmed: bool = True) -> dict[str, Any] | None:
    if path is None or not Path(path).exists():
        return None
    b = read_json(path)
    if b.get("schema_version") != TARGET_SCHEMA:
        raise InputError(f"{path}: target schema {b.get('schema_version')} unsupported")
    if require_confirmed:
        c = b.get("confirmation")
        if not c or c.get("fingerprint") != b.get("fingerprint"):
            raise InputError(
                f"{path}: target geometry not confirmed (or edited after "
                f"confirmation). Run `trilobite-calibrate board` to confirm."
            )
    return b


def save_board(path: Path, board: dict[str, Any]) -> Path:
    return write_json(path, board)


def diagram(
    board: dict[str, Any], out_png: Path, image: np.ndarray | None = None, image_caption: str = ""
) -> Path:
    """Annotated board diagram (squares, inner corners with IDs, axes), optionally
    beside a representative recorded image, for confirmation."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    sq_c, sq_r = board["squares"]
    px, py = board["pitch_mm"]
    ncols = 2 if image is not None else 1
    fig, axes = plt.subplots(1, ncols, figsize=(6.5 * ncols, 4.8), dpi=110)
    ax = axes[0] if ncols == 2 else axes
    for c in range(sq_c):
        for r in range(sq_r):
            dark = (c + r) % 2 == 0
            ax.add_patch(
                plt.Rectangle(
                    ((c - 1) * px, (r - 1) * py),
                    px,
                    py,
                    color="#333" if dark else "#eee",
                    ec="#999",
                    lw=0.5,
                )
            )
    for (i, j), p in board_points(board).items():
        ax.plot(p[0], p[1], "o", color="#d85a30", ms=5)
        ax.annotate(
            f"I{i}J{j}",
            (p[0], p[1]),
            xytext=(3, 3),
            textcoords="offset points",
            fontsize=7,
            color="#1d9e75",
        )
    ax.annotate(
        "",
        xy=(1.2 * px, 0),
        xytext=(0, 0),
        arrowprops={"arrowstyle": "->", "color": "#185fa5", "lw": 2},
    )
    ax.annotate(
        "",
        xy=(0, 1.2 * py),
        xytext=(0, 0),
        arrowprops={"arrowstyle": "->", "color": "#185fa5", "lw": 2},
    )
    ax.text(1.25 * px, 0, "+x (I)", color="#185fa5", va="center", fontsize=9)
    ax.text(0, 1.3 * py, "+y (J)", color="#185fa5", ha="center", fontsize=9)
    ax.set_xlim(-px * 1.2, (sq_c - 1) * px + px * 0.2)
    ax.set_ylim((sq_r - 1) * py + py * 0.2, -py * 1.2)
    ax.set_aspect("equal")
    ax.set_title(
        f"{board['target_id']}: {sq_c}x{sq_r} squares = "
        f"{board['inner_corners'][0]}x{board['inner_corners'][1]} inner corners, "
        f"{px:g} x {py:g} mm",
        fontsize=9,
    )
    ax.set_xlabel("mm (board frame, z = 0 on print)")
    if image is not None:
        ax2 = axes[1]
        lo, hi = np.percentile(image, [1, 99.7])
        ax2.imshow(image, cmap="gray", vmin=lo, vmax=hi)
        ax2.set_title(image_caption or "representative recorded micro-image", fontsize=9)
        ax2.set_xlabel("native u (px)")
        ax2.set_ylabel("native v (px)")
    if board.get("symmetric_180"):
        fig.text(
            0.01,
            0.01,
            "180-degree symmetric board: I/J origin fixed per view by convention",
            fontsize=8,
            color="#854f0b",
        )
    fig.tight_layout()
    out_png = Path(out_png)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png)
    plt.close(fig)
    return out_png
