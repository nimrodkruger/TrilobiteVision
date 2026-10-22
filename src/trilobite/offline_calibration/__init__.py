"""Offline calibration of recorded Trilobite Vision data.

Implements docs/offline-calibration-architecture.md: inventory and admission
of native recordings, ROI resolution, quality/hold segmentation, radiometric
references and static stacks, partial-board feature extraction with anchored
board identities, a compact ray-consistent focused-plenoptic model, staged
fitting, frozen held-out validation, ray-table export, and supervised visual
review checkpoints between stages.

Runs on a desktop with NumPy, SciPy and OpenCV. Nothing here imports the
application, camera drivers or the web server.

Entry point: `python -m trilobite.offline_calibration --help`
(installed as `trilobite-calibrate`).
"""

ANALYSIS_SCHEMA_VERSION = 1

__all__ = ["ANALYSIS_SCHEMA_VERSION"]
