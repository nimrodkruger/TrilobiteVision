"""Versioned dataset manifest and run configuration. Unknown fields are errors.

The manifest lists the actual recordings; it never synthesises N paths or
assumes X seconds. Source metadata stays authoritative: nothing here can
supply a crop scale or lattice. The only route to substituted geometry is
the explicit, per-recording `pilot_overrides` file (architecture section 13),
which is development-only and marks everything downstream provisional.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .contracts import InputError

DATASET_SCHEMA_VERSION = 1


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TargetRef(Strict):
    geometry_file: str = Field(description="Confirmed target JSON from the board setup stage")


class SessionSpec(Strict):
    id: str
    path: str
    role: Literal["target", "dark", "flat", "validation"] = "target"
    calibration_group: str
    nominal_duration_s: float | None = None
    cameras: list[str] | None = None


class TemporalSpec(Strict):
    mode: Literal["off", "diagnostic", "pose_prior"] = "off"
    max_gap_s: float = 0.35
    innovation_sigma: float = 4.0

    @model_validator(mode="after")
    def _no_pose_prior(self) -> TemporalSpec:
        if self.mode == "diagnostic":
            raise ValueError("temporal.mode=diagnostic is specified in the architecture but not "
                             "implemented in this delivery; use off (the default)")
        if self.mode == "pose_prior":
            raise ValueError(
                "temporal.mode=pose_prior is experimental and not part of "
                "this delivery; use off or diagnostic"
            )
        return self


class AdmissionSpec(Strict):
    # "none": reject any chunk whose header, size and index do not reconcile.
    # "intact_rows": explicit salvage, admit rows fully present AND named by
    # the index; the chunk is marked incomplete. Never invents frames.
    salvage: Literal["none", "intact_rows"] = "none"
    allow_validity: list[str] = Field(default_factory=lambda: ["science"])


class QualitySpec(Strict):
    downsample: int = 4
    dark_signal_ratio: float = 1.6  # ROI p99 / bias below this => no illuminated signal
    still_shift_px: float = 0.25  # frame-to-frame content shift below => stationary
    moving_shift_px: float = 1.0  # above => moving
    min_corr: float = 0.85  # tile correlation below => content changed
    max_hold_drift_px: float = 0.5  # cumulative content drift allowed inside one hold
    min_hold_frames: int = 4
    max_gap_s: float = 0.35


class DetectionSpec(Strict):
    sigmas: list[float] = Field(default_factory=lambda: [2.0, 3.0, 4.5])
    min_scales: int = 2
    rel_threshold: float = 0.25  # of the strongest saddle in the ROI
    abs_threshold: float = 0.02
    aperture_fraction: float = 0.35  # envelope / ROI-envelope max for admission
    refine_window: int = 4
    max_refine_shift_px: float = 2.0
    grid_tolerance: float = 0.28  # fraction of local spacing
    noise_sigma_px: float = 0.3  # used when covariance is unavailable
    frame_stride: int = 1


class ModelInit(Strict):
    f_px: float = Field(-180.0, description="virtual-camera focal length, px (sign = inversion)")
    kappa_mm_per_px: float = 0.02
    nominal_distance_mm: float = 400.0
    pixel_pitch_mm: float = 0.00345


class AnalysisSpec(Strict):
    coordinate_frame: Literal["sensor"] = "sensor"
    roi_policy: Literal["recorded_boxes_only"] = "recorded_boxes_only"
    review_policy: Literal["supervised_checkpoints", "batch"] = "supervised_checkpoints"
    motion_mode: Literal["stationary_holds", "frames", "holds_and_frames"] = "holds_and_frames"
    temporal: TemporalSpec = Field(default_factory=TemporalSpec)
    segmentation_overrides: str | None = None
    split_file: str | None = None
    preprocessing_candidates: list[Literal["raw", "dark_only", "dark_and_static_stack"]] = Field(
        default_factory=lambda: ["dark_only", "dark_and_static_stack"]
    )
    model_candidates: list[Literal["focused_compact", "focused_radial2"]] = Field(
        default_factory=lambda: ["focused_compact", "focused_radial2"]
    )
    acceptance_policy: str | None = None
    random_seed: int = 17
    admission: AdmissionSpec = Field(default_factory=AdmissionSpec)
    quality: QualitySpec = Field(default_factory=QualitySpec)
    detection: DetectionSpec = Field(default_factory=DetectionSpec)
    model_init: ModelInit = Field(default_factory=ModelInit)
    pilot_overrides: str | None = None
    manual_anchors: str | None = None
    development_only: bool = False
    max_views_per_session: int = 60
    split_fractions: dict[str, float] = Field(
        default_factory=lambda: {"train": 0.6, "tune": 0.2, "test": 0.2}
    )


class Resources(Strict):
    workers: int = 1
    memory_budget_mb: int = 2048


class DatasetManifest(Strict):
    schema_version: int
    dataset_id: str
    target: TargetRef
    sessions: list[SessionSpec]
    analysis: AnalysisSpec = Field(default_factory=AnalysisSpec)
    resources: Resources = Field(default_factory=Resources)

    @model_validator(mode="after")
    def _checks(self) -> DatasetManifest:
        if self.schema_version != DATASET_SCHEMA_VERSION:
            raise ValueError(
                f"dataset schema_version {self.schema_version} unsupported "
                f"(this code reads {DATASET_SCHEMA_VERSION})"
            )
        ids = [s.id for s in self.sessions]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate session ids in manifest")
        if not any(s.role == "target" for s in self.sessions):
            raise ValueError("manifest lists no target recordings")
        if self.analysis.pilot_overrides and not self.analysis.development_only:
            raise ValueError(
                "pilot_overrides requires analysis.development_only: true -- "
                "substituted metadata can never feed a production run"
            )
        return self


class Dataset:
    """A loaded manifest plus the directory its relative paths resolve against."""

    def __init__(self, manifest: DatasetManifest, base: Path, source: Path):
        self.m = manifest
        self.base = Path(base)
        self.source = Path(source)

    def resolve(self, rel: str | None) -> Path | None:
        if rel is None:
            return None
        p = Path(rel)
        return p if p.is_absolute() else (self.base / p).resolve()

    def session_path(self, sid: str) -> Path:
        for s in self.m.sessions:
            if s.id == sid:
                return self.resolve(s.path)
        raise KeyError(sid)

    def raw(self) -> dict:
        return self.m.model_dump(mode="json")


def load_dataset(path: Path) -> Dataset:
    path = Path(path)
    if not path.exists():
        raise InputError(f"dataset manifest {path} does not exist")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        manifest = DatasetManifest.model_validate(data)
    except ValidationError as exc:
        raise InputError(f"{path}: invalid dataset manifest:\n{exc}") from None
    except yaml.YAMLError as exc:
        raise InputError(f"{path}: not valid YAML: {exc}") from None
    return Dataset(manifest, path.parent.resolve(), path.resolve())
