# Offline calibration strategy for the focused plenoptic rig

Reviewed 2026-10-20. Status: recommended design, not a measured calibration.

## 1. Recommendation

Use **target-based bundle adjustment on raw micro-image coordinates**, with a shared focused-plenoptic model, staged optimisation and held-out recordings to select model complexity. Generate the dense per-pixel ray table from that compact fitted model afterwards.

This preserves the earlier strategy's useful shared-geometry approach, but replaces its unsupported accuracy promises, preference for nearly fronto-parallel targets and assumptions about identifying partial checkerboards. The user reports successful video and image streaming from all sensors. Existing documents describe two mono IMX296 sensors, 1456 x 1088 pixels, approximately 100 px lenslet pitch and no usable defocus blur. Treat dimensions as nominal; measure overlap and usable field rather than assuming them.

Here a **micro-image** is the raw patch under one lenslet. A decoded sub-aperture image is a different construction. Fit raw observations before relying on calibrated image synthesis.

This strategy supersedes conflicting recommendations in [calibration-spec.md](calibration-spec.md), especially its distortion placement, absolute principal-plane identifiability claim, partial-board detection recipe and acquisition/validation sections. That file remains a historical proposed implementation, not a validated optical model. This update does not implement the fitter.

## 2. Six values per pixel: the output contract

Rig-specific scope: left and right point in different directions and require
separate intrinsics plus a full relative rigid transform. Calibrate only the
retained per-lenslet ROI boxes derived from each recording's JSON variables,
including its own crop scale, lattice and orientation. No fixed crop value or
fallback is permitted; missing required metadata is an input error. Preserve
recording-specific domains; outside pixels remain invalid in the ray export.
Temporary pilot-only exception: architecture section 13 documents how to use
intact current frames and explicitly traced still-sidecar/manual metadata
substitutions for development while acquisition bugs are fixed. These results
remain provisional and cannot become accepted calibration by visual approval.
The architecture's rig-specific requirements define crop semantics and how to
handle insufficient shared target visibility. Its supervised visual checkpoints
require inspection of ROIs, cleaning, patches/feature IDs, fits and validation
before accepting their downstream results.

For each usable native sensor pixel, export:

```text
ray[u,v] = (ox, oy, oz, dx, dy, dz)
X(t) = o + t*d,     ||d|| = 1
```

Origins are in millimetres, directions point into the scene, and axes and pixel-centre conventions are explicit. These are six stored values, not six independent parameters. A 3D oriented line has four degrees of freedom: direction normalisation removes one redundancy and origin displacement along the line removes another. Three Euler angles would introduce meaningless roll about the ray; azimuth/elevation can be derived from the unit direction.

Use the point nearest the rig origin as a canonical ray origin: `o = q - d*(d dot q)`, where `q` is any point on the line. This avoids reference-plane intersection singularities at wide angles. Canonicalise again after transforming to the rig frame.

Include validity, lenslet ID, coverage/confidence, calibration version and acquisition settings. Aperture borders, dead pixels and unusably dark regions should be invalid. Distinguish model extrapolation from well-observed pixels. Six float32 values at 1456 x 1088 require approximately 36.3 MiB per sensor before masks.

One effective ray approximates a finite optical bundle; PSF, angular acceptance and radiometry are separate. Strong asymmetric blur can bias this approximation.

**A fixed ray table does not imply a fixed pixel-to-pixel registration at all depths.** Parallax means view-to-view warping requires scene depth, a reference plane or an infinity approximation. Calibration remains fixed while correspondence changes.

## 3. Literature and options

Published methods inform this recommendation; no published error figure guarantees this rig's accuracy.

| Method | Contribution | Fit to this system |
|---|---|---|
| Dansereau et al., CVPR 2013 [1] | Lenslet-camera calibration and rectification in ray space | Useful foundation; demonstrated Lytro configuration is not a drop-in focused-2.0 model. |
| Strobl & Lingenauber, CVIU 2016 [2] | Separates brightness-related and depth-related estimation | Adopt staged fitting; their derived brightness/depth image pipeline is not our primary measurement path. |
| Zhang et al., 2016 [3] | Seven-parameter two-parallel-plane model tested on focused cameras | Compact alternative baseline; still needs appropriate distortion and lattice handling. |
| Labussiere et al., CVPR 2020 / extended 2021 preprint [4] | Raw-image calibration using feature positions and defocus blur | Relevant if blur becomes measurable; unnecessary latent blur/focal-length parameters otherwise. |
| Fleith et al., LiFCal, 2024 [5] | Focused-plenoptic bundle adjustment on micro-image points | Preferred modern starting reference for the geometric model. Adapt to known target geometry and offline fitting. |
| Schops et al., CVPR 2020 [6] | Generic central/non-central spline camera models | Fallback for reproducible residuals compact optics cannot explain; requires denser coverage. |
| Pattern-free Plenoptic 2.0 Camera Calibration, MMSP 2022 [7] | Intrinsics from rendered sub-aperture images | Optional cross-check; less attractive with limited overlap and an available metric target. |

LiFCal uses a thin main lens and pinhole microlenses; its supplementary distortion construction acts on raw coordinates and micro-image centres. Use that consistent construction as a first candidate rather than an arbitrary scene-space warp. Known board points, static bursts and a shared rig transform are our proposed adaptation, not a claim that the released pipeline already supports this exact workflow. Its author page links paper and code. [5]

Target-free fitting adds unknown scene geometry and correspondence work. Here a known target supplies scale and identifiable features, and long exposures favour stationary holds. Minimal overlap still needs testing: neither a target nor many frames guarantees observable plenoptic baselines.

## 4. Model hierarchy and identifiability

Start with a regular MLA lattice, shared effective plenoptic geometry, objective principal point and shared distortion, board poses, and one rigid transform per additional sensor. Keep physical lenslet centres, observed micro-image centres and the objective principal point distinct. Initialise from flats, UI alignment, mechanical dimensions and nominal optics. Fit effective geometry before interpreting every coefficient as a physical spacing.

Compare nested candidates on the same held-out poses:

1. Shared geometry and low-order raw-coordinate distortion.
2. More flexible smooth objective distortion, or a suitable angular wide-angle parameterisation, if field-edge residuals justify it.
3. Physical MLA-to-sensor tilt/misalignment if supported by residuals.
4. Regularised per-lenslet centre offsets only if validation improves.
5. A coarse non-central ray correction field if systematic errors remain.

Do not start with independent per-tile camera calibration or hundreds of free offsets. Small image patches can leave focal scale, pose and principal point poorly conditioned. Smooth distortion justifies sharing; it does not prove that two radial coefficients suffice for a wide-FOV objective. Select complexity from evidence, not optical component count.

A generic correction should use lenslet indices and local pixel coordinates separately. Do not smooth across adjacent raw pixels on opposite sides of lenslet boundaries: the ray map is discontinuous there. Tie corresponding local coordinates across the array instead. Generic non-central calibration [6] motivates the fallback; this lenslet-aware structure is our adaptation.

### Ray consistency

Each fixed sensor pixel must map to one fixed object-space line. Test by unprojecting a pixel, sampling multiple points along that ray at different ranges, then projecting back to the same pixel.

The old specification's scene warp `X_d = X*g(X/Z,Y/Z)` followed by projection from displaced virtual centres does not generally preserve straight object-space rays. Replace it with consistent raw-coordinate distortion/inversion or a ray-space model. This is a mathematical concern, not a measured error claim about the rig.

### Gauges and conditioning

- Fix the rig frame; measured board scale fixes metric units. Locating a physical housing or principal plane requires an additional datum.
- In the old undistorted model `p = c + f*(X_xy-kappa*c)/(Z-D)`, adding an equal axial shift to every board translation and `D` changes no image. Multiple unknown board distances alone cannot locate `D` relative to a physical lens plane. Fix a coordinate convention or add an independently measured datum; do not rely on distortion to break this ambiguity.
- Remove constant and affine modes from optional lenslet offsets: `sum(delta_c)=sum(i*delta_c)=sum(j*delta_c)=0`, otherwise they duplicate the lattice origin/basis.
- Inspect Jacobian singular values and parameter correlations after gauge fixing. Repeat from plausible initialisations. Repeated frames at one pose do not remove degeneracies.
- Report ray/prediction uncertainty, not just optical coefficients. Datasheet agreement is a plausibility check, not validation.

The earlier lambda discussion also mixed mechanical and optical quantities: `b` is mechanical separation; `a` is a conjugate distance determined by `b` and microlens focal length under a thin-lens approximation. Objective focus changes the overall mapping, but need not change microlens `a/b` itself.

## 5. Acquisition: a few recordings, many stationary poses

Record repeated **move, settle, hold** intervals. Reject motion and settling offline. Support or clamp the board; long exposures can blur even slow hand movement. Use bright, diffuse, stable illumination without saturation or flicker.

The following is a pilot plan, not a sufficiency guarantee:

| Recording | Starting plan | Purpose |
|---|---|---|
| Capped darks | 50-100 frames at each intended exposure/gain after thermal settling | Bias, temporal row noise, hot pixels and drift |
| Uniform illuminated field | 50-100 frames before and after target work | Masks, lattice initialisation, flat field and stability |
| Target | Roughly 25-40 distinct static holds within a few recordings; initially 10-30 clean frames per hold | Geometry and coverage |
| Validation | Reserve complete poses and preferably a separate recording | Generalisation and preprocessing checks |

Vary pitch/yaw in both directions, include some roll and field translation, and span at least three well-separated useful ranges. Include moderate tilts, approximately 15-40 degrees where image quality permits, and some near-normal poses. These are starting values; conditioning and coverage determine when enough data exists. The earlier claim that tilt scarcely matters is unjustified when focal scale, board poses and distortion are jointly estimated.

Cover every lenslet **and usable local coordinates within each lenslet** across the session. One corner per tile is insufficient. Every tile need not see the board in every frame. Keep a connected observation graph linking poses, lenslets and sensors. Shared features between neighbours are especially useful for baseline constraints; measure overlap at multiple depths.

Lock focus, aperture, mounting, resolution, crop and gain. Preserve native uncompressed/lossless frames rather than preview video, with actual exposure, timestamps, sequence IDs, dropped-frame records and temperature if available. Warm up until measured stability, rather than assuming a fixed 20 minutes suffices.

For free-running sensors, associate by stationary hold and timestamps, not equal frame indices. A common static board pose is valid without precise synchronisation only while board and rig truly stay still. Motion needs synchronisation or a temporal model.

## 6. Target and partial-board identity

Required implementation detail (2026-10-22): provide an explicit user board-setup
stage for inner-corner counts, measured pitch/units, orientation and target ID,
with an annotated diagram and confirmation. Retain useful partial patches via
local feature detection and anchored global grid indexing; do not require a
complete board or independent pose solution per tile. Unanchored repeated-grid
patches remain ambiguous rather than receiving guessed IDs. The architecture's
section 12 specifies this process and blur-aware quality assessment without
requiring PSF estimation.

Use a rigid matte target with measured scale and verified flatness. Curvature can masquerade as distortion. Test square sizes using actual near/far/tilted images; 15-25 pixels per square is a reasonable first experiment for 100-pixel micro-images, not a universal requirement.

A cropped unlabelled checkerboard has unknown board offset and possible orientation ambiguities. Low reprojection error does not prove correct IDs. Prefer a board with distributed identifiable markers or ChArUco, **provided markers resolve in the small tiles**. Pilot the darkest/smallest patches first. If markers consume too much resolution, use larger ID anchors and propagate through connected overlap/temporal tracks from verified anchors; reject ambiguous components. A conventional reference image can help label corners without serving as metric ground truth.

OpenCV SB already returns subpixel locations. Its larger-board and marker metadata support targets extending beyond the field, not arbitrary occlusion or global identity for every unmarked patch. Additional `cornerSubPix` is an experiment, not guaranteed improvement. [8]

Current `src/trilobite/calibration/detect.py` requests a complete configured checkerboard per tile; it does not implement the required partial-patch identity pipeline. Its success count is not a final coverage metric.

## 7. Row noise and offline extraction

Measure the noise first. An initial additive hypothesis is:

```text
I_t(x,y) = signal_t(x,y) + dark(x,y) + row_t(y) + residual_t(x,y)
```

Test illumination dependence; multiplicative bands need different treatment.

1. Use darks to distinguish fixed offsets, per-frame rows, temporal correlation, hot pixels and exposure/temperature dependence. Flats help separate signal-dependent effects.
2. Subtract a matched dark estimate. Estimate dynamic rows from genuine reference pixels if available or verified stable masked areas. Lenslet gaps are not automatically dark references; test stray light and scene leakage.
3. On stationary bursts, temporal differences against a robust reference can isolate row fluctuations because the static scene cancels. Absolute bias still needs a separate reference; flicker, drift and motion can confound this approach.
4. Robustly combine only stationary frames, retaining variance/outlier masks. Independent noise falls approximately with square root of frame count; fixed/correlated bands do not. Stop extending bursts when localisation precision plateaus.
5. Detect on a documented contrast-mapped copy if needed, preserving native linear data for feature fitting and uncertainty. Reject saturated/dark/aperture-edge features and minimise resampling.

Do not blindly subtract image row means: the board contributes real row structure, so this can move corners. Smoothing and frequency notches can also bias localisation. Compare dark-only correction, temporal stacking and proposed row filtering on identical holds, measuring corner displacement as well as variance. Local intensity fits with regularised row-offset nuisance parameters are an optional diagnostic, not an established solution for this rig.

Estimate covariance from independent burst subsets, including directional uncertainty and common row effects. Avoid treating correlated frames as independent geometric evidence. Reserve another recording to validate preprocessing choices.

## 8. Optimisation

Individual frames are the base observations. Each video has its own length;
stacking and temporal diagnostics are optional and strictly confined to that
recording. Never connect trajectories across separate recordings. Sufficiently
localisable individual frames may contribute independently without a static
hold or smoothing model.

1. Index recordings, segment holds and attach settings, board IDs and processing provenance.
2. Initialise masks/lattice from flats and alignment. Flat centroids are uncertain observed image centres, not exact physical lenslet centres.
3. Extract globally identified sensor-coordinate corners. Retain repeat detections for noise assessment or combine into one covariance-weighted observation per hold.
4. Initialise poses/shared optics using broad multi-lenslet observations and nominal geometry. Tiny-patch PnP differences are not a reliable standalone baseline estimate.
5. Fit compact geometry with fixed/strongly constrained lattice; release distortion then supported misalignment/offset terms. Finish with joint refinement of accepted intrinsics, board poses and rig transforms.
6. Compare candidates on fixed validation splits and export only after ray-consistency checks pass.

For known board point `B_n` and observation `z[h,c,l,n]`:

```text
minimise sum rho(||L^-1 * (project(theta_c,l,T_c*T_h*B_n)-z)||^2)
         + supported geometry priors + smoothness penalties
```

`h` denotes hold, `c` sensor, `l` lenslet; `L*L^T` is observation covariance. Use sparse least squares and a robust loss. Resolve identity errors before fitting. Keep measured board geometry fixed unless independent evidence justifies shape corrections; do not deform it freely to hide optical error. Do not overweight long holds.

## 9. Validation and deliverables

Split by whole pose/recording, never neighbouring frames of one hold. On held-out poses freeze calibration and estimate only board pose; where possible use one feature subset for that pose and score another. Independently measured distances/geometry are needed for absolute accuracy.

Report:

- Native-pixel median, RMS and 95th-percentile residuals by lenslet, local position, field radius, depth, tilt and exposure.
- Angular errors and point-to-ray distances at stated ranges. Pixel-equivalent conversion needs the local projection Jacobian, not a single wide-field scale.
- Triangulation/known-distance error where overlap supports it. Wrong rays can intersect, so closest approach alone is insufficient.
- Repeatability across recordings, burst subsets and initialisations, and correlations with sensor row, brightness and filter choice.
- Coverage/extrapolation masks, uncertainty, conditioning, unit directions and forward/inverse consistency. Distortion must remain invertible over the valid domain without folds.

Treat 0.2 px as a provisional engineering goal, to reconcile with observed repeatability and downstream requirements. Metric error can grow with range even for correct fixed rays; the previous demand that error never grow with depth was too strong.

Before real fitting, verify synthetic known geometry with lenslet rotation, partial visibility and row noise. Rendering and fitting the identical model checks implementation only; perturbed optics or an independent renderer are needed to investigate model mismatch. Hardware validation remains essential.

Deliver compact model, per-sensor and rig-frame ray tables/masks, identified observations/covariances, acquisition and preprocessing manifests, fixed validation split and report. Preserve raw recordings for refitting.

## 10. Next steps

Implementation handoff: [offline-calibration-architecture.md](offline-calibration-architecture.md)
defines modules, recording adapters, data contracts, restartable stages and
acceptance tests for N recorded sessions. Smooth translation within an explicitly
connected sequence is an optional temporal outlier diagnostic, disabled by
default; it is not a substitute for row-noise correction or static exposures.

1. Pilot dark/flat/static-board recordings at multiple ranges/tilts to establish noise, overlap and ID readability.
2. Select target dimensions/identity scheme from the pilot and check baseline observability.
3. Implement the offline extractor and compact fitter with explicit gauges and a pixel-to-ray contract.
4. Validate shared distortion models before adding lenslet offsets or spline corrections.
5. Export rays and update `calibration-spec.md` into an implementation contract once demonstrated on real data.

Unresolved inputs are measured FOV/overlap, noise statistics, target readability and required angular/metric accuracy. They do not prevent choosing this workflow, but prevent specifying final model order, exposure, frame count or achieved accuracy now.

## References

1. Dansereau, Pizarro & Williams, *Decoding, Calibration and Rectification for Lenselet-Based Plenoptic Cameras*, CVPR 2013. [Paper](https://openaccess.thecvf.com/content_cvpr_2013/papers/Dansereau_Decoding_Calibration_and_2013_CVPR_paper.pdf).
2. Strobl & Lingenauber, *Stepwise Calibration of Focused Plenoptic Cameras*, CVIU 145, 2016. [Author repository](https://elib.dlr.de/103337/).
3. Zhang et al., *Unconstrained Two-parallel-plane Model for Focused Plenoptic Cameras Calibration*, 2016. [Preprint](https://arxiv.org/abs/1608.04509).
4. Labussiere et al., *Blur Aware Calibration of Multi-Focus Plenoptic Camera*, CVPR 2020; extended *Leveraging blur information for plenoptic camera calibration*, 2021. [Extended preprint](https://arxiv.org/abs/2111.05226).
5. Fleith, Ahmed, Cremers & Zeller, *LiFCal: Online Light Field Camera Calibration via Bundle Adjustment*, 2024. [Paper/supplement](https://arxiv.org/html/2408.11682v1), [project/code](https://lifcal.github.io/).
6. Schops, Larsson, Pollefeys & Sattler, *Why Having 10,000 Parameters in Your Camera Model is Better Than Twelve*, CVPR 2020. [Paper](https://arxiv.org/abs/1912.02908).
7. *Pattern-free Plenoptic 2.0 Camera Calibration*, MMSP 2022. [Author postprint](https://dipot.ulb.ac.be/dspace/bitstream/2013/352469/3/MMSP2022_pattern_free_calibration_postprint.pdf).
8. OpenCV, SB checkerboard detector documentation. [Official documentation](https://docs.opencv.org/4.x/d9/d0c/group__calib3d.html).
