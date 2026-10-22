"""Typed records, identifiers and coordinate conventions. Stated once.

Coordinates
-----------
* Analysis is in **native sensor coordinates**: the pixels exactly as stored
  in a recording chunk, with no rotation or mirror applied.
* Arrays are indexed ``[v, u]``. Geometry uses ``(u, v)`` with ``(0, 0)`` at
  the centre of the top-left native pixel, ``u`` right and ``v`` down.
* Half-open integer boxes ``[u0, u1) x [v0, v1)``.
* ``T_A_B`` maps coordinates from frame B into frame A. Rigid transforms are
  stored as rotation vector (rad) + translation (mm). The rig frame is the
  left camera frame: ``T_rig_left = I``.
* Camera frame: x along +u, y along +v, z forward into the scene
  (right-handed). Board frame: x along the board's I axis, y along J, z = 0
  on the printed surface.

Identifiers
-----------
* frame key ``(session_id, camera_id, seq)``; seq is never globally unique.
* lenslet ID ``"L{i:+03d}{j:+03d}"`` in the native-frame lattice indices.
* observation key adds ``view_id, lenslet_id, target_id, feature_id``.
* feature ID ``"I{I}J{J}"`` = inner corner at board column I, row J.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

COORDINATE_CONVENTION = {
    "frame": "sensor",
    "array_index": "[v,u]",
    "pixel_origin": "centre of top-left native pixel is (0,0)",
    "u": "right",
    "v": "down",
    "boxes": "half-open [u0,u1) x [v0,v1)",
    "transform_naming": "T_A_B maps B coordinates into A",
    "rotation": "rotation vector, radians",
    "length_unit": "mm",
    "camera_frame": "x=+u, y=+v, z forward (right-handed)",
    "rig_frame": "left camera frame",
}

ROLES = ("target", "dark", "flat", "validation")
VIEW_STATUSES = ("accepted", "review_required", "rejected")
ROI_CLASSES = ("identified", "unanchored", "ambiguous", "edge_only", "insufficient_signal", "empty")
SEGMENT_KINDS = ("stationary", "moving", "dark", "unknown")

# Exit statuses, distinct per failure class (architecture section 9).
EXIT_OK = 0
EXIT_INPUT_ERROR = 2
EXIT_INTERRUPTED = 3
EXIT_NUMERICAL_FAILURE = 4
EXIT_VALIDATION_REJECTED = 5
EXIT_AWAITING_REVIEW = 6
EXIT_AWAITING_INPUT = 7


class CalibrationError(Exception):
    """Base for pipeline failures that carry a distinct exit status."""

    exit_status = EXIT_NUMERICAL_FAILURE
    kind = "numerical_failure"


class InputError(CalibrationError):
    """Corrupt or missing input, invalid config. Actionable by the user."""

    exit_status = EXIT_INPUT_ERROR
    kind = "input_error"


class MetadataError(InputError):
    """Required per-recording metadata is missing or conflicting."""

    kind = "missing_metadata"


class InsufficientObservations(CalibrationError):
    kind = "insufficient_observations"


class UnobservableGeometry(CalibrationError):
    kind = "unobservable_geometry"


class AwaitingReview(CalibrationError):
    exit_status = EXIT_AWAITING_REVIEW
    kind = "awaiting_review"


class AwaitingInput(CalibrationError):
    exit_status = EXIT_AWAITING_INPUT
    kind = "awaiting_input"


def lenslet_id(i: int, j: int) -> str:
    return f"L{int(i):+03d}{int(j):+03d}"


def parse_lenslet_id(s: str) -> tuple[int, int]:
    return int(s[1:4]), int(s[4:7])


def feature_id(I: int, J: int) -> str:  # noqa: E741 - board column/row names
    return f"I{int(I)}J{int(J)}"


def parse_feature_id(s: str) -> tuple[int, int]:
    a, b = s[1:].split("J")
    return int(a), int(b)


def frame_key(session_id: str, camera_id: str, seq: int) -> str:
    return f"{session_id}/{camera_id}/{int(seq)}"


@dataclass
class FrameRef:
    session_id: str
    camera_id: str
    seq: int
    chunk_file: str
    row: int
    shape: tuple[int, int]
    dtype: str
    t_mono_ns: int | None
    t_wall_ns: int | None
    sensor_timestamp_ns: int | None
    validity: str
    observed_max: int | None
    group: str
    admitted: bool
    admission_note: str = ""

    @property
    def key(self) -> str:
        return frame_key(self.session_id, self.camera_id, self.seq)


@dataclass
class RoiBox:
    lenslet_id: str
    i: int
    j: int
    u0: int
    u1: int
    v0: int
    v1: int
    centre_u: float
    centre_v: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Detection:
    view_id: str
    lenslet_id: str
    u: float
    v: float
    score: float
    cov: tuple[float, float, float] | None  # (cuu, cuv, cvv) px^2, None = unavailable
    local_i: int | None = None
    local_j: int | None = None
    parity: int | None = None
    status: str = "candidate"
    reason: str = ""
    detector: str = "hessian_saddle_multiscale+cornerSubPix"


@dataclass
class Observation:
    view_id: str
    camera_id: str
    session_id: str
    lenslet_id: str
    target_id: str
    feature: str
    u: float
    v: float
    cov: tuple[float, float, float] | None
    x_mm: float
    y_mm: float
    z_mm: float
    status: str  # accepted / ambiguous / rejected
    reason: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)
