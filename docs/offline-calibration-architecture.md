# Offline calibration architecture and implementation handoff

Updated: 2026-10-22. **Design contract for a future implementation.** Module names,
commands and schemas below are proposed, not claims of existing functionality.
The scientific policy is [calibration-strategy.md](calibration-strategy.md).
This document defines what another implementing model should build.

The clarifications in section 12 are mandatory implementation requirements.

## 1. Objective and boundaries

Input: N independently timed recordings with durations X_1 ... X_N, from C sensors, plus
dark/flat recordings, measured target geometry and optical configuration.
Durations, sensor counts and frame rates may differ. Output: a validated shared
camera model, six-value per-pixel rays, validity/coverage maps and a reproducible
report. Processing runs on a desktop without camera hardware or the web server.

The primary workflow is stationary holds embedded in long recordings. Retain
moving frames for diagnostics/tracking, but exclude exposure-blurred frames from
geometric fitting. Smooth translation is an **optional hypothesis**, initially
used only to flag temporal outliers. It does not remove sensor row noise or
recover information lost during exposure. Do not require a trajectory model to
complete the first useful implementation.

Do not build a new recorder, live calibration UI, dense scene reconstruction,
neural denoiser or general-purpose video editor. First support native recorded
arrays. A conventional video import adapter can follow, with explicit limits
on radiometric validity and missing metadata.

## 2. Existing code to integrate

### Rig-specific requirements

**Two differently pointed cameras.** `left` and `right` have separate intrinsic
models, lattices, masks and preprocessing references. Share model structure,
not fitted coefficients, unless data explicitly supports a constrained model.
Their relative orientation is not assumed parallel or equal to a nominal
pointing angle. Fix the left frame as the rig frame and estimate the full
six-degree-of-freedom right-to-left rigid transform `T_left_right`.

Both cameras need not see the same board in every hold or see identical board
corners. A shared static target with known coordinates can connect them through
different visible portions. Include enough jointly observed, varied holds to
constrain the relative transform and validate it. If there are no such links,
use an independently measured rigid target arrangement/rig transform with
recorded uncertainty, or report that only separate camera-frame calibration is
possible. Moving an untracked board from one disjoint FOV to another does not
establish the rig transform. Never fabricate alignment from nominal angles.

**Calibrate only the recorded lenslet ROIs.** Import `crop_scale` from each
recording's JSON metadata, together with its other recorded variables. There
is no fixed crop scale, no default of 0.7 and no reuse of another recording's
value. Resolve the metadata separately for each recording and camera, including
pitch, offsets, rotation, reference dimensions and orientation. Record the
source JSON path and field for every imported value. Use the source schema's
units and the shared extraction code's rounding/clipping rules; the existing
`MLAParams.crop_scale` means box side divided by lenslet pitch.

Missing or conflicting required metadata must produce an actionable input error
before ROI-dependent processing, never a guessed crop or a current UI default.
The explicitly scoped temporary pilot exception in section 13 permits documented
substitutions for development; it never changes this production admission rule.
Different recordings may have different retained boxes: preserve their domain
masks separately, restrict each observation to its own recording's mask and
bind each exported ROI mask to the recording/configuration it represents.
Do not silently replace these domains with their union or intersection.

Save each box as native-sensor half-open integer bounds `[u0,u1) x [v0,v1)`,
lenslet ID and extraction/orientation metadata, plus the exact boolean domain
mask. Reuse `trilobite.optics.mla` extraction semantics. Review and freeze these
ROIs before feature fitting; later optimisation of optical centres must not
silently move the operating boxes. Changing a box creates a new ROI artifact
and invalidates feature selection, validation, review and export downstream.

All geometric observations, coverage denominators, residual plots and ray
exports are restricted to these boxes intersected with the optical-validity
mask. Reject overlapping boxes with ambiguous lenslet ownership. Feature
refinement support must stay inside its ROI; reject edge features or reduce the
support explicitly. Full frames can be retained for dark/row-noise diagnostics
and visual context, but outside-ROI corners never enter calibration. No fitted
rays are advertised outside the ROI union: full-size exports contain NaNs and
false validity there. A compact per-ROI export is optional, with exact mapping
back to native pixels. Reduced inter-lenslet scene overlap is allowed; it must
be reflected in observability diagnostics rather than overcome by expanding ROIs.

| Existing component | Reuse or constraint |
|---|---|
| `src/trilobite/recording/chunks.py` | Writer of NPY chunks and index JSON; journal is written last. Treat disk format as authoritative. |
| `src/trilobite/recording/buffer.py` | Frame metadata includes exposed `seq`, `t_mono`, `t_wall`, optional `sensor_timestamp`, validity and reservations. |
| `scripts/read_capture.py` | `open_recording`, `Recording.frames`, accounting/schema checks. Extract reusable reader logic rather than implementing a competing parser. |
| `tests/test_recording_roundtrip.py` | Existing reader/writer and missing-index behaviour must remain compatible. |
| `matlab/tv_read_recording.m`, `tv_recording_frame.m` | Independent interpretation of disk format; useful reference and compatibility fixtures. |
| `src/trilobite/calibration/detect.py` | Complete-pattern SB detector, not a partial-board ID solution. Reuse local detection where valid. |
| `src/trilobite/calibration/presence.py` | Cheap candidate/coverage screening; presence is not a labelled observation. |
| `src/trilobite/calibration/settings.py` | Nominal optical/board settings can initialise the new model; old equations are not automatically the final model. |
| `src/trilobite/processing/stages/plenoptic.py` | Lattice/crop geometry can be shared behind an explicit coordinate contract. |

Use the maintained `trilobite` package, not the legacy `flyeye` tree. Keep the
existing script CLI working when extracting its reader into a library. Reader
library failures should be typed exceptions; the script converts these to its
existing CLI behaviour.

Native recordings contain sensor-frame pixels; existing Python/MATLAB display
readers may orient them. Add an explicit `coordinate_frame="sensor"` reader
option without silently changing existing defaults. Analysis stays in native
sensor coordinates. Display copies carry an invertible transform back to them.

## 3. Domain objects and identity

Keep these concepts distinct:

- **Dataset:** one analysis collection, including all recordings and references.
- **Session:** here, one recorder start/stop directory with its own duration.
  A source parent `session_*` folder can contain several such recordings.
- **Sequence:** explicitly declared uninterrupted target/rig motion segment.
  Strictly contained within one recording; never links separate recordings.
- **Calibration group:** sensors/settings sharing one fixed optical state.
  Focus, aperture, crop or mounting changes create a new group unless a supported
  transform/model explicitly accounts for the change.
- **Hold:** interval of verified target/rig stationarity within a sequence.
- **View:** one selected frame or static stack for a sensor and hold. A moving
  frame has its own pose/time, never the common hold pose.
- **Observation:** identified board feature seen through one lenslet in a view.

All IDs are stable strings or integers with a documented namespace. A frame key
is `(session_id, camera_id, seq)`; sequence numbers are never globally unique.
An observation key additionally includes `view_id, lenslet_id, target_id,
feature_id`. Never infer board identity from corner enumeration order.

Use integer source nanoseconds where available. Store the clock domain and
timestamp meaning; do not assume clocks are aligned across sensors/hosts or
that a timestamp marks exposure midpoint. Store unknown exposure as null.
Normalised relative seconds are derived for numerical work. Missing timestamps
permit still/hold analysis with explicit annotations, not invented motion timing.

## 4. Package structure

Proposed library: `src/trilobite/offline_calibration/`.

```text
offline_calibration/
  cli.py                 commands and exit statuses; no numerical algorithms
  config.py              versioned dataset/run schemas and validation
  contracts.py           typed records, coordinate and unit conventions
  artifacts.py           atomic writes, manifests, fingerprints, resume logic
  pipeline.py            dependency graph and stage runner
  ingest.py              adapter to shared native recording reader
  inventory.py           accounting, compatibility groups, source validation
  quality.py             frame statistics, clipping, blur and motion evidence
  segmentation.py        sequence boundaries, holds, manual overrides
  radiometry.py          dark/flat models and noise statistics
  preprocessing.py       row correction candidates and static burst stacking
  lattice.py             aperture masks, lattice initialisation and uncertainty
  targets.py             board geometry and globally unique feature definitions
  detection.py           candidate corners/markers; local refinement
  association.py         feature IDs, tracks and ambiguous component handling
  selection.py           coverage, balanced sampling and fixed data splits
  temporal.py            optional track/pose outlier diagnostics
  geometry/
    base.py              projection/unprojection interface
    focused.py           compact focused-plenoptic model
    distortion.py        consistent distortion and inversion
    corrections.py       optional lenslet/smooth residual extensions
    transforms.py        SE(3), sensor/display coordinate transforms
  fitting/
    initialise.py        pose and shared optical initial estimates
    residuals.py         whitened geometric residuals and priors
    gauges.py            fixed frame, scale, affine offset constraints
    solve.py             staged sparse optimisation and checkpoints
    conditioning.py      observability and uncertainty diagnostics
  validation.py          frozen-model held-out evaluation and model comparison
  export.py              streamed native-resolution ray tables and masks
  report.py              static HTML, JSON summaries and diagnostic figures
  review.py              checkpoint galleries, decisions and invalidation
```

Prefer small pure numerical functions with injected config and file readers.
No imports of `Application`, camera drivers or web routes. Add an isolated
desktop calibration dependency extra when implementing; do not change Pi
runtime dependencies. NumPy, SciPy and an OpenCV build supporting the selected
target detector are sufficient starting candidates. If ChArUco needs a contrib
wheel, resolve the existing headless/contrib wheel conflict explicitly rather
than installing both. Record exact tested dependency versions in each run.

## 5. Data flow and saved artifacts

```mermaid
flowchart TD
  A[Dataset manifest and native recordings] --> B[Inventory and admission]
  B --> C[Quality scan and sequence segmentation]
  B --> D[Dark and flat models]
  C --> E[Static stacks and preprocessing]
  D --> E
  D --> F[Lattice and aperture masks]
  E --> G[Features and global identities]
  F --> G
  G --> H[Coverage selection and frozen splits]
  G --> T[Optional temporal flags]
  T --> H
  H --> I[Staged shared-model fitting]
  I --> J[Held-out validation and comparison]
  J --> K[Model and ray-table export]
  B --> L[Report and provenance]
  J --> L
```

Suggested run directory, separate from immutable inputs:

```text
run/
  run.json                 run ID, config, code/dependency versions and status
  source-manifest.json     content fingerprints and metadata provenance
  inventory.sqlite         frames, references, clocks, accounting and admission
  quality.sqlite           per-frame measurements and reasons
  segments.json            sequences/holds and explicit operator overrides
  references/              dark/flat/noise arrays plus JSON descriptors
  stacks/                  mean, variance, sample counts, masks and membership
  lattice/                 parameters, masks and fit diagnostics per sensor
  observations.sqlite      detections, IDs, covariance, track and rejection data
  split.json               immutable train/tune/final-test membership
  candidates/<model-id>/   config, fit checkpoints, metrics and diagnostics
  validation/              comparative metrics and acceptance decisions
  export/                  compact model, rays, masks and metadata
  report/index.html        portable report; no server required
  reviews/                 checkpoint galleries and versioned decisions
  stages/<stage>.json      dependency fingerprints and completion records
```

Use SQLite for indexed records and NPY arrays for large numerical artifacts,
plus human-readable JSON/YAML descriptors. This avoids millions of small files
and supports memory-mapped arrays. Schema migrations must be explicit; never
load pickled model objects as the interchange contract.

Minimum records:

| Record | Required information |
|---|---|
| FrameRef | frame key; chunk path/row; shape/dtype/bit semantics; native orientation; clocks; validity/reservations; group; optional exposure/gain with provenance |
| Segment | session/sequence IDs; actual start/end timestamps or explicit frame membership; motion/stationary/unknown; evidence; manual override; discontinuity reasons |
| View | sensor/group; hold/frame identity; source FrameRefs; representative time; stack count/effective sample count; processing fingerprint |
| Detection | view/lenslet; native `(u,v)`; detector/refiner; score; 2x2 covariance or uncertainty-unavailable flag; optional marker evidence |
| Observation | Detection reference; target/feature ID; board `(x,y,z)` in mm; association evidence/confidence; accepted/ambiguous/rejected; reason |
| FitResult | model schema/type; parameter blocks; gauges; board/rig transforms; training IDs; loss/prior settings; convergence and conditioning; provenance |
| ValidationResult | frozen fit ID; split ID; metrics with units/sample counts; per-region coverage; acceptance gates and failures |

Store arrays as `[v,u]`; geometry uses `(u,v)`, with `(0,0)` at the centre of the
top-left native pixel, u right and v down. Define model/rig handedness in the
model schema. `T_A_B` maps coordinates from B into A; all rigid transforms use
this naming and carry units. Reject silent x/y or transform-direction changes.

## 6. Functional contracts by stage

### A. Inventory and admission

Discover schema-supported journals and chunk indexes; reconcile index lengths,
NPY headers, file sizes and frame accounting. Detect duplicate seq IDs, missing
indexes, missing chunks, truncated arrays, clock resets and setting changes.
Compute actual covered duration and gaps; nominal N and X are planning metadata.

Normal operation rejects unsupported schemas and malformed chunks. Explicit
salvage mode may admit independently indexed intact chunks, marked incomplete;
it never invents missing frames/timestamps. Preserve source validity ceilings.
Science admission does not mean optical quality; keep these separate fields.
Diagnostic/unvalidated sources may run through exploratory analysis but cannot
silently produce an accepted science export.

Group compatible optics and reference conditions. Missing exposure/gain must be
reported, or supplied as an explicit user annotation with provenance, not read
as zero or inferred from brightness. Dark/flat matching has a recorded policy
and rejects unsupported interpolation. A group with no usable references can
run a labelled uncorrected experiment, not claim noise correction.

### B. Quality, segmentation and stacking

Scan in streaming batches. Measure clipping, intensity, row statistics,
sharpness and motion on stable valid regions. Cheap downsampled screening may
select candidates; precise geometry uses full native data.

Produce stationary/moving/unknown intervals with evidence. Detect resets and
large gaps before constructing tracks. Allow reviewed interval/feature
annotations in a separate file; record who/what supplied them. Reject unsafe
stacks if rotation or translation occurs, even if intensity statistics look
stable. Never average moving frames using a single whole-image warp: a
plenoptic array's local geometry and exposure blur make that unsafe.

Static stack output includes robust mean, temporal variance, valid counts,
outlier mask, source members and a correlation-aware uncertainty estimate.
Keep unstacked subset measurements for detecting preprocessing bias. Mean
variance is not automatically pixel variance divided by frame count.

### C. Features and IDs

Separate candidate detection from association. A detected saddle with unknown
board coordinates is not a calibration observation. Support interchangeable
target providers: complete checkerboard, identified partial checkerboard, and
marker-assisted board as implemented. Useful partial-board support is required for the first calibration-capable
delivery; a complete-pattern detector alone is insufficient.

Map all results back to native pixels; retain crop/resampling transformations.
Resolve duplicate feature claims, orientation ambiguity and disconnected ID
components. Association may use same-sequence tracks and an independently
initialised geometry hypothesis, but must preserve evidence and reject circular
confidence based only on a small fit residual. Retain rejected measurements for
review; never silently discard them.

### D. Coverage and selection

Summarise lenslet coverage, local-pixel bins, field angles if provisionally
available, board tilt/range diversity and sensor/pose graph connectivity.
Select diverse holds rather than every frame. Use the same observation pool
and splits for all candidate models; report any candidate-specific exclusions.

Reserve train, tuning and final-test whole sessions/holds before model
selection. Tune complexity and preprocessing only on train/tuning data. Final
test is evaluated after selection; if reused for decisions it becomes tuning
data and a new final test is required. Keep all frames of a hold and all sensors
of that hold in the same split. If N is too small, use held-out holds and label
the weaker independence; never claim separate-session validation.

### E. Geometry and fit

Define this numerical interface independently of solver/storage:

```python
class RayCameraModel(Protocol):
    def project(self, points_camera_mm, lenslet_ids):
        # Return native uv, validity and optional local Jacobians.
        ...
    def unproject(self, uv_native, lenslet_ids):
        # Return origin_mm, unit_direction, validity.
        ...
    def parameter_blocks(self): ...
    def to_manifest(self): ...
```

`project` is conditioned on lenslet ID because one object point can appear in
multiple micro-images. Both directions must share distortion and conventions.
Forward/inverse tests at many ranges are mandatory. Fail cleanly outside the
valid optical domain; do not return a plausible finite coordinate as success.

Fit geometry first, then supported distortion and lattice corrections; finish
jointly. Whiten residuals with observation covariance, use a robust loss and
fix documented gauges. If covariance is unavailable, use an explicit configured
noise assumption and report it. Do not manufacture extremely small variance
from repeat frames. Save each stage, initial values, parameter scales, priors,
convergence reason and conditioning. Detect disconnected or rank-deficient
problems instead of treating solver termination as calibration success.

For static shared holds, board pose is common across sensors and rig extrinsics
are shared across sessions in the same group. Unsynchronised moving frames do
not share a pose. Optional physical priors cannot masquerade as measured
parameter identifiability. Additional model families plug into the same
interface, so validation can compare predictions rather than coefficient names.

### F. Validation and export

Freeze camera parameters; estimate only nuisance poses for held-out boards.
Use separate feature subsets for pose estimation/scoring where feasible.
Report native-pixel, angular and metric errors, with local conversions and
explicit ranges, plus independent geometry checks when available.

Acceptance policy is a versioned config: coverage, conditioning, repeatability,
error limits and required independent data. Thresholds must be specified from
project needs; missing thresholds yield `review_required`, not automatic pass.
Statuses are `accepted`, `review_required`, `rejected`. A solver may complete
successfully while calibration is rejected.

Export accepted models by default. An explicit experimental export retains
its status prominently. Stream rays in sensor row blocks to NPY arrays shaped
`[H,W,6]` in both camera and rig frames; use mm origins, normalised directions,
canonical nearest-origin points and invalid NaNs plus a mask. Store coverage,
lenslet IDs and uncertainty summaries separately. Mark unmeasured model
extrapolation. Reopen exported files and verify metadata, shape, normalisation
and sampled round trips before marking export complete.

## 7. Visual inspection and optional temporal diagnostics

### Visual review between processing stages

Visual inspection is a first-class deliverable, not only a final report.
Default execution is supervised: pause at the checkpoints below and write a
portable HTML gallery plus machine-readable summary. The implementing model
must deliver these views alongside each corresponding stage, not postpone them
until all numerical processing is finished. This is an offline inspection tool;
it does not require modifying the live acquisition UI.

| Checkpoint | Required inspection views | Downstream work held pending review |
|---|---|---|
| Source and ROI | Left/right native frames side by side; coordinate axes; lenslet IDs; exact retained boxes; excluded shading; clipping/ownership warnings | Final ROI-restricted observations |
| Cleaning and holds | Matched raw/corrected/stacked crops with linked intensity scales; difference image with its own labelled scale; row profiles; variance maps; motion/hold timeline and rejected frames | Final feature extraction |
| Patches and features | Clickable patch atlas for each camera; native overlay and enlarged patch; detected corners and board IDs; accepted/ambiguous/rejected colours and reasons; covariance ellipses where available | Fitting |
| Fit diagnostics | Observed versus predicted corners; scaled residual arrows; per-ROI residual heatmaps; coverage by local pixel bin; error versus range/tilt; left/right rig axes and available common-target views | Model acceptance |
| Validation and export | Held-out overlays, candidate comparison, failure reasons; ray-direction maps and validity/ROI masks; selected rays in rig coordinates with camera axes | Accepted export |

Provide selectors for session, camera, hold, lenslet, preprocessing candidate
and accepted/rejected status. Show zoomable native-resolution crops, not only
downsampled mosaics. Sample representative and worst cases and permit opening
any observation by ID; every visual links to source frame IDs, timestamps and
processing parameters. Label display-only contrast adjustments explicitly.
Shared raw/corrected scales prevent contrast changes masquerading as cleaning.
Show excluded pixels distinctly so missing calibration is not mistaken for a
dark image region or good coverage. Quantitative diagnostics accompany views;
an attractive image alone cannot establish unbiased corners.

The first implementation can use generated HTML with selectors and per-checkpoint
JSON decision files; a local browser review service is optional. Support
`review` and `approve` CLI commands, with `reject`/annotation decisions as well.
Record reviewer, timestamp, checkpoint ID, artifact/config fingerprints and
notes. Editing intervals, ROIs or feature decisions creates explicit annotation
artifacts and recomputes affected stages; never mutate the original detections.

Approval only authorises continuation for the inspected artifacts. It does not
override failed numerical acceptance gates. Invalidate approval after any
relevant upstream/config change. Resume waits at the next unapproved gate.
An explicitly selected batch mode may generate all previews without pausing,
but cannot mark them human-reviewed or silently publish an accepted export
when the run's review policy requires approval. Expensive independent work may
continue while a gate is pending; dependent committed results must wait.

### Temporal modes

User hypothesis: consecutive acquisitions within a sequence may have smooth
translation. Make three explicit modes: `off` (default), `diagnostic`, and
`pose_prior` (experimental, not part of first delivery).

In diagnostic mode:

1. Track identified features within each declared sequence using actual times.
   Keep lenslet identity and board identity separate. A feature moving between
   lenslets does not have a continuous raw-pixel trajectory across the boundary.
2. Where geometry and observations support it, estimate independent board poses
   with uncertainty. Otherwise use local feature tracks only as weak evidence.
3. Estimate robust local translation velocity/acceleration and flag innovations
   relative to uncertainty. Require sufficient observations and bounded gaps;
   no extrapolation across missing intervals, resets or target repositioning.
4. Report flags, not altered corner coordinates. Default action is review or
   reduced confidence; automatic rejection needs corroborating image/ID evidence.
5. Compare calibration with and without these flags on the same held-out set.

Smooth 3D translation does not imply constant image velocity, and smooth
translation alone does not constrain rotation. Real acceleration and stop/start
motion are allowed. Never smooth Euler angles or impose motion across unrelated
holds/sessions. Temporal linkage across separate recordings is prohibited, even with compatible
clocks. Contiguous chunk files within one recording may be linked using indexes.

If later enabling a pose prior, use a time-scaled acceleration penalty, e.g.
`v_i=(t_i-t_(i-1))/(time_i-time_(i-1))`, then differences of neighbouring
velocities divided by their midpoint time separation. Here `t_i` is 3D board
translation, not a timestamp. Normalise by a configured physical acceleration
scale, use a robust loss, and document irregular-time weighting. Rotation needs
an independently justified SO(3) prior or remains unconstrained. Keep prior
residuals separate from image residuals in reports. Do not add this prior to
held-out evaluation to make errors appear smaller.

No trajectory prior deblurs long exposures. Do not average moving frames or
replace detected corners with predicted ones. The optional model may identify
outliers; row-noise correction remains a radiometric task.

## 8. Scale, scheduling and restart behaviour

Planning estimates with separate durations and sensor formats per recording:

```text
nominal_frames = sum_r(X_r * sum_c(fps_r_c))
raw_bytes = sum_r_c(X_r * fps_r_c * width_r_c * height_r_c * bytes_per_pixel_r_c)
```

Actual indexes determine work, not these estimates. For two 1456 x 1088 uint16
sensors at 30 fps, storage is about 190 MB/s, or 11.4 GB/minute (decimal).
Long exposure may lower achievable frame rate; do not hard-code 30 fps.

Memory must be bounded independently of N and X: memory-map chunks, process
short batches/holds, limit open maps and stream ray export. Feature tables may
be large; index/query on disk and compact selected observations before fitting.
Avoid one task per pixel. Parallelise independent sessions/sensors or batches
with a bounded worker pool and a single coordinated artifact/database writer.
Limit nested numerical-library threads. Solver work operates on selected
observations, not all video frames.

Every stage stores schema version, config subset, code/version fingerprint,
dependency artifact fingerprints and input content hashes. Hash source bytes
once in streaming fashion and cache verification; path/mtime alone is not a
scientific identity. Configuration changes invalidate only dependent stages:
changing a solver prior does not re-decode recordings, while changing row
correction invalidates stacks, detections and downstream fits.

Write into temporary artifacts, flush/close, validate, then atomically rename
and publish a completion manifest. A crash leaves incomplete work untrusted.
One run lock prevents competing writers. Cancellation completes the current
bounded unit or saves a checkpoint; resume skips only verified completed work.
SQLite transactions and short-lived file handles must work on Windows.

Emit machine-readable progress containing stage, session/sensor, completed and
total units, elapsed time, throughput, rejection counts and memory estimate.
No precise ETA until representative throughput exists. Keep a structured error
summary; distinguish corrupt input, insufficient observations, unobservable
geometry, numerical failure and failed scientific validation.

## 9. Proposed command interface

These commands become available only after implementation:

```text
trilobite-calibrate inspect dataset.yaml
trilobite-calibrate run dataset.yaml --output analysis/run-001 --until observations
trilobite-calibrate run dataset.yaml --output analysis/run-001 --resume
trilobite-calibrate fit analysis/run-001 --candidate compact
trilobite-calibrate review analysis/run-001 --checkpoint features
trilobite-calibrate approve analysis/run-001 --checkpoint features --reviewer operator
trilobite-calibrate validate analysis/run-001 --candidate compact
trilobite-calibrate export analysis/run-001 --candidate compact
trilobite-calibrate report analysis/run-001
```

`inspect` is read-only. `run` records resolved config before work and never
overwrites an incompatible run. Candidate experiments create distinct folders.
Return distinct nonzero statuses for input/config error, interrupted work,
numerical failure and validation rejection; reports remain available on failure.
The library exposes the same stages without spawning CLI subprocesses.

Example proposed dataset manifest (paths are relative to the manifest):

```yaml
schema_version: 1
dataset_id: rig-calibration-001
target:
  geometry_file: targets/board.json
  # File supplies measured mm coordinates, IDs, target type and uncertainty.
sessions:
  - id: target-001
    path: recordings/target-001
    role: target
    calibration_group: optics-A
    nominal_duration_s: 120
  - id: dark-001
    path: recordings/dark-001
    role: dark
    calibration_group: optics-A
  - id: flat-001
    path: recordings/flat-001
    role: flat
    calibration_group: optics-A
analysis:
  coordinate_frame: sensor
  roi_policy: recorded_boxes_only
  review_policy: supervised_checkpoints
  motion_mode: stationary_holds
  temporal: {mode: off}
  segmentation_overrides: null
  split_file: splits.json
  preprocessing_candidates: [dark_only, dark_and_static_stack]
  model_candidates: [focused_compact]
  acceptance_policy: acceptance.json
  random_seed: 17
resources:
  workers: 2
  memory_budget_mb: 2048
```

The manifest lists actual sessions; no array of N synthetic paths or assumption
of exactly X seconds. Source metadata remains authoritative; annotations cannot
silently override it. Reject unknown fields and conflicting settings. Separate
analysis schema version from the recorder's existing disk schema version.

## 10. Delivery sequence and acceptance tests

Build in these increments; do not implement every optional module first.

| Increment | Usable result | Required evidence |
|---|---|---|
| 1. Reader and inventory | N sessions inspected without loading all pixels | Native orientation, drops, missing timestamps, duplicate IDs, bad chunks, schema rejection; existing round-trip tests still pass. |
| 2. Quality and holds | Reviewable segments, dark/flat statistics and static stacks | Known motion/rotation excluded; fixed rows do not falsely average away; memory bounded as duration grows. |
| 3. Identified observations | Exportable feature table, coverage and immutable splits | Partial-patch identity ambiguity is rejected; crop transforms round-trip; hold/sensor leakage absent. |
| 4. Compact geometry | Synthetic calibrated model and diagnostic real-data fit | Known rays recovered modulo explicit gauges; multi-depth projection round trips; rank-deficient input fails intelligibly. |
| 5. Validation and export | Complete offline end-to-end result/report | Independent held-out evaluation, unit/coordinate checks, reopened ray tables, reproducible resume after interruption. |
| 6. Optional improvements | Candidate row corrections, temporal flags, richer optics | Ablation against unchanged baseline/splits; complexity justified by tuning and final-test evidence. |

Each increment must include its checkpoint gallery. Add acceptance tests for:
non-parallel left/right cameras with different intrinsics; absent cross-camera
constraints producing an unidentifiable rig transform; exact crop membership
and rounding; different JSON crop scales producing their respective masks;
missing crop metadata failing without a fallback; zero accepted observations
and zero valid exported rays outside
ROIs; local coverage denominators restricted to the retained boxes; and review
decisions becoming stale after ROI/preprocessing changes. Verify a representative
gallery manually: linked image scales, IDs, excluded regions, selectors and
source references must be understandable, not merely present in generated HTML.

Maintain a small recorded-format fixture with two sensors, unequal timestamps,
dropped frames, asymmetric orientation and a partial final chunk. Add synthetic
scenes with known geometry, partial boards and controlled noise. Test both
implementation consistency and deliberate model mismatch; identical renderer
and fitter alone are not optical validation. No hardware accuracy claim until
a real independent recording has been evaluated.

## 11. Instructions for the implementing model

Read this document and the strategy, inspect current recording schemas/tests,
then implement increments 1-5 in order. Keep scientific choices configurable
and report assumptions. Start with one demonstrably ray-consistent compact
model; do not copy the superseded distortion formula from the older spec.
Do not promote presence detections to known board coordinates or use temporal
smoothness to fabricate observations. Preserve native data and compatibility
with existing readers. Deliver code, meaningful tests, a worked synthetic
example and an explicit list of hardware validation still outstanding.

The first implementation is complete when a supplied dataset can run offline,
resume after interruption, produce traceable labelled observations, fit and
validate a compact model, and export correctly defined rays or explain why
validation prevents acceptance. A report saying insufficient data is a valid
software outcome, but is not a successful camera calibration.

## 12. Frame-based processing, partial targets and board setup

### Independent recordings and optional temporal processing

Treat individual frames as the fundamental observations. Each recording has its
own duration, clock, gaps and frame count. The source parent session directory
is an organisational container, not one continuous video. Temporal smoothing,
tracking and pose priors must never cross recording boundaries. Within a video,
reset them at gaps or discontinuities. Contiguous storage chunks of the same
video may be processed together using the recorded indexes.

The pipeline must support independent frame selection/detection/fitting without
stacking, stationarity or a trajectory model. A sufficiently sharp moving frame
can contribute its own pose. Static holds permit optional averaging and shared
poses; they are not mandatory for all observations. Distinguish optical blur
from exposure-motion blur where evidence permits; do not reject every frame
simply because it was recorded while the board was moving.

### Explicit user board-parameter stage

Add a board setup form or CLI wizard before metric feature association. Import
an existing definition if available, then show it for confirmation. Require:

- Physical target ID/type and recordings using that target.
- Inner-corner counts along both axes, clearly distinguished from square counts.
- Measured square pitch and units; permit different horizontal/vertical pitch.
- Origin, axis directions and printed orientation.
- For coded boards, dictionary, marker IDs/layout and marker dimensions.

Record measurement uncertainty and flatness limitations when known; unknown
precision must remain unknown. Display an annotated diagram with squares,
corners, IDs and axes beside a representative recorded image. Save confirmed
geometry in a versioned target JSON with provenance and confirmation record.
Acquisition metadata can prefill fields, but image pixel spacing cannot determine
physical scale. Unknown scale allows inspection/unlabelled detection, not an
accepted metric calibration. Target edits invalidate association, fits and
reviews as appropriate, without unnecessarily redoing unchanged image cleaning.
This setup/review step is required, not merely a path to a pre-existing JSON.

### Partial-board strategy: use local evidence, establish global identity

Do not require the entire checkerboard inside a lenslet ROI, or enough corners
to solve an independent pose for that tile. The common board pose is constrained
by the combined observations across useful tiles/cameras.

1. Detect local checker saddles and edge intersections at multiple scales within
   each recorded ROI. Assemble local row/column adjacency where supported.
   Whole-board detection is a useful seed but not a gate for patch admission.
2. Anchor global board indices using identified/full patches, readable markers,
   or reviewed manual board-index annotations. Propagate through verified shared
   features across lenslets or tracks within the same recording. Local grid
   indices remain distinct from absolute board IDs until this succeeds.
3. Explicitly test grid offsets, rotations and axis flips. Preserve multiple
   hypotheses when repeated patterns are ambiguous. Geometric consistency can
   reject candidates but a low fit residual alone cannot certify an offset.
   Unanchored components remain available for review and cannot enter the metric
   fit under invented identities.
4. Once identified, small patches contribute individual corner residuals with
   uncertainty; a tile-level corner-count/PnP threshold must not discard them.
   Assess observability over the complete connected set of observations.
5. Classify every ROI as identified/useful, unanchored/ambiguous, edge-only,
   insufficient signal or empty. Show these classes and rejection reasons in
   the patch atlas. Skip empty/tiny uninformative fragments cheaply.

Optional later extension: identified board edges may contribute distances to
projected board-edge curves when corners cannot be localised. This requires
edge identity, normal-direction uncertainty and distortion-aware projection;
arbitrary bands are not board edges and cannot become synthetic corners.
Partial identified corner support is mandatory for the first fitter; edge-only
constraints can follow after the baseline is validated.

### Blur without PSF estimation

Attempt multiscale detection with local background/contrast normalisation, then
refine on minimally processed native data using local saddle/edge models.
Compare localisation across window sizes, preprocessing candidates and repeat
frames where available. Keep blurred features whose localisation is supported,
with increased covariance; reject unresolved or unstable features. Do not
promise a fixed subpixel accuracy or use sharpening as evidence of precision.
Gradient spread and repeatability are quality measures, not recovered PSFs.
Stacking reduces noise but does not undo static optical blur. No PSF estimation
or deconvolution is required now. Preserve original crops for later PSF work.

The feature gallery must show the original blurred patch, detection overlay,
IDs, uncertainty and rejection reason at native scale and zoom. Unknown blur
cause stays unknown; do not infer defocus versus motion from one frame alone.

### Example inspection: 2026-10-22 pilot

Source: `trilobite-data_for_calib/session_20261022_162554`. This is diagnostic
pilot material, not final calibration evidence. Four recording journals report
durations 16.091, 21.543, 22.261 and 21.062 seconds; all have `complete=false`
and `stop_reason="drop ceiling exceeded"`. Planned duration is not actual
coverage. Validate intact chunks/indexes individually before using frames.

Inspection of the first stored frames from the 16:34:46 recording shows strongly
blurred repeated checker-like structures in the left image and dominant row
banding with no confidently identified board in the sampled right image. This
does not classify every frame in that recording. Display percentile stretching
was used for inspection only, separately per sensor; brightness is not directly
comparable across these previews. No corner-accuracy or PSF claim was measured.

All four recording journals lack fields named `crop_scale`, `pitch_px`, `mla`,
`pipeline` or `geometry` in the inspected JSON trees. Nearby still sidecars do
contain MLA settings, while the parent session configuration includes a
different nominal pitch. Do not substitute either for a missing per-recording
snapshot without verified provenance. Correct the acquisition metadata capture
for future recordings; this pilot may be inspected without claiming valid
ROI-restricted calibration. Both right-camera still NPY files are zero bytes;
their JSON sidecars alone do not make them readable images. Left still files
and sampled recording chunks exist, but this was not a full integrity audit.

### Additional acceptance tests

Use unequal video lengths; ensure no smoothing or track association crosses a
recording boundary; verify frame-only fitting works. Include a fixture where
no ROI contains a full board but anchored partial patches constrain the shared
pose, plus an ambiguous unanchored checker patch that stays excluded. Check
board square-count/inner-corner-count confusion, unit conversion and stale
target approvals. Test stable blurred features versus unresolved patterns and
confirm that more frames do not fabricate lost detail. Missing ROI metadata and
zero-byte NPY files must yield specific actionable errors, not generic detector
failure.

## 13. TEMPORARY: use the incomplete pilot now, replace after acquisition fixes

**2026-10-22 user-authorised development exception.** Do not block offline
implementation waiting for new captures. Use the current
`trilobite-data_for_calib/session_20261022_162554` data to exercise ingestion,
cleaning, ROI review, partial-feature extraction and provisional fitting.
New recordings will be acquired after the storage/metadata bugs are fixed.
This section is temporary pilot guidance, not permission to weaken production
validation or silently supply missing settings for future recordings.

### Still-file information and limits

The two left still sidecars contain matching `pipeline.mla` settings and their
NPY files are nonempty. They can supply useful **provisional geometry metadata**
for left-video development, but are not proof that those settings held throughout
each video. Read the values from the sidecars; do not hard-code them. The still
reference is 1088 x 1456 with 90-degree orientation, whereas sampled video arrays
are native 1088 rows x 1456 columns with no applied rotation. Transform geometry
and pixel coordinates with the existing orientation machinery; do not paste the
still boxes unchanged onto video frames or rotate the video measurements twice.
Review the resulting overlays on representative frames of each recording.

Both right still NPY files are empty. An attempted read also found the first
right still JSON unreadable; therefore even still metadata must be checked for
nonempty, parseable content rather than assumed available from its filename.
Do not synthesise missing still pixels or import left geometry as right geometry.
The parent session configuration is an initial snapshot and may be stale.

### Concrete development procedure

1. Keep source files unchanged. Inventory every recording separately, validate
   chunk/index/header consistency and admit only intact indexed frames. Record
   skipped files and real gaps. `complete=false` describes the recording, not
   proof that every saved frame is corrupt; use its intact subset explicitly.
2. Start with left frames showing useful target structure. Inspect multiple
   times in each video; one poor frame must not reject a whole recording or
   camera. Scan right frames for usable signal as well. If none supports feature
   extraction, continue left-only development and use synthetic fixtures for
   two-camera tests. The real rig transform then remains unavailable.
3. Create a separate versioned `pilot-overrides.json` in the analysis run.
   For each affected recording/camera, list the missing fields, source sidecar
   path/JSON fields, imported values, coordinate transform, reason, uncertainty
   and status `provisional`. For left MLA geometry, use the matching left still
   metadata as the initial candidate. Conflicts or visibly wrong overlays require
   adjustment/review, not silent averaging of configurations.
4. If no credible same-camera metadata exists, allow explicitly recorded manual
   lattice/ROI annotation from that camera's imagery for development only.
   Record these as manual estimates rather than recording-derived settings.
   If imagery cannot support even that, keep the camera in full-frame noise/
   integrity inspection and skip its ROI-dependent stages. No default crop
   scale or assumed symmetry between heads is introduced by this exception.
5. Produce raw/cleaned/ROI/feature galleries and obtain the existing visual
   checkpoint decisions. Review is about useful development inputs; it does not
   establish that substituted metadata is historically correct. Freeze reviewed
   provisional ROI artifacts for each recording, preserving their provenance.
6. Run frame-wise detection and partial-board association; use optional temporal
   processing only within each recording. Exclude unreadable frames and ambiguous
   feature IDs, but retain rejection reasons. Permit comparisons of preprocessing
   methods without needing a final calibration or PSF model.
7. Request board dimensions through the board setup stage when metric fitting is
   reached. Until known, continue image-space diagnostics. A deliberately chosen
   unit-square synthetic/provisional experiment must be labelled scale-unknown;
   it cannot produce millimetre-labelled origins or an accepted metric model.
8. Attempt provisional fits only if observations and geometry support them.
   Save diagnostics, parameter conditioning and optional experimental ray maps
   with `development_only` provenance and `review_required`/`rejected` status.
   Never force a fit to succeed or claim accuracy from these damaged pilot data.

Override records must be explicitly attached to each applicable recording; do
not edit acquisition JSON, infer applicability from directory proximity or carry
overrides into new videos automatically. This user instruction authorises the
pilot workflow; implementing it does not require repeatedly asking whether to
use the pilot. Actual unknown board measurements and visual review decisions
still need input at their respective stages.

### Exit criteria and removal

Progress now means a working, reviewable pipeline with realistic failure cases,
not a final rig calibration. Keep the pilot as a regression fixture for partial
writes, missing metadata, blur and banding. Once corrected recordings exist,
create a fresh run with ordinary metadata admission, no pilot substitutions,
and fresh review/validation artifacts. Re-run feature extraction and fitting;
do not reuse provisional fit acceptance. Archive the pilot exception/override
record with its results and remove it from the default workflow. Updating the
recorder to save complete per-camera geometry/settings snapshots is follow-up
acquisition work, not implemented by this documentation change.
