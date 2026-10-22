"""Rigid transforms. `T_A_B` maps coordinates from frame B into frame A (mm).

Stored as a rotation vector (rad, axis * angle) and a translation (mm).
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.spatial.transform import Rotation


@dataclass(frozen=True)
class SE3:
    rvec: np.ndarray        # (3,) rad
    t: np.ndarray           # (3,) mm

    @classmethod
    def identity(cls) -> SE3:
        return cls(np.zeros(3), np.zeros(3))

    @classmethod
    def from_vector(cls, v: np.ndarray) -> SE3:
        v = np.asarray(v, float)
        return cls(v[:3].copy(), v[3:6].copy())

    def vector(self) -> np.ndarray:
        return np.r_[self.rvec, self.t]

    @property
    def R(self) -> np.ndarray:
        return Rotation.from_rotvec(self.rvec).as_matrix()

    def apply(self, X: np.ndarray) -> np.ndarray:
        """X: (..., 3) in frame B -> frame A."""
        return np.asarray(X, float) @ self.R.T + self.t

    def apply_dir(self, d: np.ndarray) -> np.ndarray:
        return np.asarray(d, float) @ self.R.T

    def inverse(self) -> SE3:
        Rt = self.R.T
        return SE3(Rotation.from_matrix(Rt).as_rotvec(), -Rt @ self.t)

    def __matmul__(self, other: SE3) -> SE3:
        """(T_A_B @ T_B_C) = T_A_C."""
        R = self.R @ other.R
        return SE3(Rotation.from_matrix(R).as_rotvec(), self.R @ other.t + self.t)

    def as_dict(self) -> dict:
        return {"rvec_rad": self.rvec.tolist(), "t_mm": self.t.tolist(),
                "convention": "T_A_B maps B coordinates into A"}


def apply_vec(v: np.ndarray, X: np.ndarray) -> np.ndarray:
    """Apply a 6-vector transform to points (fast path for residuals)."""
    R = Rotation.from_rotvec(v[:3]).as_matrix()
    return X @ R.T + v[3:6]


def canonical_origin(q: np.ndarray, d: np.ndarray) -> np.ndarray:
    """Point of the line {q + t d} nearest the frame origin (d unit): q - d (d . q)."""
    return q - d * np.sum(d * q, axis=-1, keepdims=True)
