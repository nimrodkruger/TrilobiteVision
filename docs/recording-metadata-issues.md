# Recording metadata issues found in the 2026-10-22 pilot

Source: `trilobite-data_for_calib/session_20261022_162554`, inspected by the
offline calibration pipeline (`analysis/pilot-20261022/run-001`). These are
recorder and acquisition-side problems that left the still sidecars and the
video recordings describing the camera geometry inconsistently. Each needs a
fix before calibration recordings can pass normal admission.

## 1. Video journals carry no MLA or crop snapshot

`recording.json` has no `pipeline`, `mla`, `crop_scale`, `pitch_px`,
rotation or offset fields for any head. Still sidecars carry `pipeline.mla`,
so the stills do record the geometry but the videos do not. The video ROIs
cannot be resolved from the recording itself.

**Fix:** write a per-head snapshot of the full MLA parameters (pitch,
rotation, offsets, crop scale, reference size and reference orientation)
into the journal at Start. Mark it as captured at arm time.

## 2. The journal's orientation disagrees with the camera configuration

All four journals record `plan.orientation.<head>.rotate_deg = 0`, with
`pixels_oriented: false`. The stills of the same session record
`rotate_deg = 90`, and `session.json` configures both cameras at 90°. The
pixel data confirm the 90° clockwise relationship: still = native video
rotated 90° clockwise (correlation 0.92 against alternatives ≤ 0.32).

The video pixels are native sensor frames, so no pixel was mis-stored. But
the journal does not state the orientation the operator was working in. A
reader applying the journal's transform therefore shows the video 90° away
from the stills, and MLA parameters measured in the display frame cannot
be mapped back without outside knowledge.

**Fix:** record the configured orientation for each head even when pixels
are stored unoriented. Keep `pixels_oriented` for whether it was applied.

## 3. The still MLA alignment does not match the imagery

The left still sidecars (`raw_left_000001`, `raw_left_000003`) agree with
each other but not with their own pixels:

| Quantity | Sidecar | Measured from imagery |
|---|---|---|
| Pitch | 102.0 px | ≈105–106 px |
| Rotation | −2.5° | ≈ −2.6° |
| Origin | 0.8 lenslet off a micro-image centre | — |

The resulting median lenslet-centre error is 20–36 px in video frames, with
an edge-lenslet error of a few tens of px. `session.json` explains why:
after the sensor's raw format changed (`unknown` to `R16`), the saved MLA
alignment was deliberately **not restored**. The values in the stills are
therefore a partial re-alignment made in the session, not a verified one.

**Fix:** block still or recording capture for calibration while the MLA
alignment is marked "needs re-alignment" after a sensor change, or record
that state in the sidecar and journal. Recording flat-field frames would let
the lattice be measured independently of operator alignment.

## 4. The session configuration snapshot is stale

`session.json` holds the start-of-session configuration: MLA disabled,
`pitch_px = 20`, `fps = 30`, exposure 8 ms and gain 1.0. The recordings ran
at 20 fps, and the stills show exposure 16 ms and gain about 4.95. The
session file is not a valid source for any recording's settings.

**Fix:** write per-recording and per-still settings snapshots, which
mostly exist for stills already. Label `session.json` as initial state only.

## 5. Exposure and gain are absent from the video journals

Stills record `ExposureTime`, `AnalogueGain`, `DigitalGain`,
`SensorBlackLevels` and the requested/effective controls. Recording
journals record none of these, per frame or per recording. Dark matching
and radiometry for video therefore cannot be checked against stills.

**Fix:** store effective controls per head in the journal, and per frame
in the index where they can change.

## 6. Right-camera stills are empty files

Both right still files, `raw_right_000002_*.npy` and its `.json`, plus the
`000004` pair, are **zero bytes**. The left stills from the same moments
are intact. The right camera therefore has no geometry record of any kind,
and its pilot ROIs had to be estimated from imagery.

**Fix:** verify size and readability after writing, as the chunk writer
already does with `verify_size`, and surface a failed still save to the
operator.

## 7. Integrity problems in the recordings themselves

- **Recording without a journal:** `rec_20261022_163131` has empty
  `left/` and `right/` folders and no `recording.json`. It was presumably
  aborted before the first chunk; nothing marks why.
- **Truncated chunk:** `rec_20261022_163446/right/rec_right_00002.npy`
  is 312,213,504 bytes. Its index and journal describe 117 complete frames
  (370,686,080 bytes, `complete: true`), but only 98 rows exist on disk.
  The writer verifies size at close, so the truncation probably happened
  later, for example while copying off the SSD.
- **Journal accounting disagreement:** recomputing from the files, 3 frames
  per head in `rec_20261022_163446` are unaccounted for (neither stored nor
  inside a recorded gap). The journal claims 0.
- **Every recording incomplete:** all four recordings stopped with
  `stop_reason: "drop ceiling exceeded"`. They dropped 11–13 % of frames
  against a 10 % ceiling, and none reached the planned 60 s
  (16–22 s actual).

**Fix:** checksum or verify size on transfer, and record an abort reason
when a recording directory is abandoned. Reconcile the journal's
`unaccounted` count with the index at close.

## Summary

| # | Problem | Effect on calibration |
|---|---|---|
| 1 | No MLA/crop snapshot in video journals | ROIs not admissible from the recording |
| 2 | Journal orientation 0° vs configured 90° | Still geometry needs outside knowledge to map onto video |
| 3 | Still MLA alignment wrong (pitch 102 vs ≈105.5 px) | Still-derived boxes off by 20–36 px |
| 4 | Stale session snapshot | No valid fallback source |
| 5 | No exposure/gain in video journals | Dark/radiometric matching unverifiable |
| 6 | Zero-byte right stills | No right-camera geometry at all |
| 7 | Missing journal, truncated chunk, accounting gap, drop-ceiling stops | Fewer admissible frames, salvage needed |

## Resolution (recorder changes, 2026-10-22)

What changed in the code, and what the code cannot fix. The pilot recordings
themselves are not altered; the changes apply from the next recording.

| # | Change | Where | Still needs a person |
|---|---|---|---|
| 1 | Per-head MLA snapshot (pitch, rotation, offsets, crop scale, reference size and orientation, requested controls) written into every journal as `geometry`, `captured_at: "arm"`. A second snapshot at Start is stored as `geometry_at_start` with `changed_since_arm`. | `RecordingManager.arm_context`, `CameraRuntime.geometry_snapshot` | — |
| 2 | Cause: the orientation was registered when the camera opened, before the saved state (rotation 90°) was restored. It is now re-registered after restore, after every orientation change, and again when a plan is built. The journal also records `plan_orientation_matches_configured`. `pixels_oriented` is unchanged and still says whether it was applied. | `Application.start`, `RecordingManager.refresh_geometry` | — |
| 3 | After a sensor change the head is flagged `needs_realignment`. Recording (burst and continuous) is refused until the operator confirms the alignment (`POST /api/alignment/<head>/confirm`, or the *Confirm alignment* button). Editing the grid does not clear the flag; it is reported as `grid_edited_since_flag`. Override per call with `allow_unverified_alignment`; the journal records the override. Stills are not refused (they are needed to re-align) and carry the state in `acquisition.alignment`. The flag survives a restart. | `CameraRuntime`, `RecordingManager.arm_context` | **Re-align the left grid** (sidecar pitch 102.0 px against ≈105–106 px measured). Flat-field recording is not implemented. |
| 4 | `session.json` is labelled `snapshot: "initial state at start-up"` and `valid_for_recording_settings: false`. Per-recording settings are in each journal (`geometry.heads.*.controls_requested`, `fps_configured`, `rate`, `effective_controls`). | `Application.start` | — |
| 5 | Effective `ExposureTime`, `AnalogueGain`, `DigitalGain` are stored per frame in the chunk index and summarised per head in the journal (`effective_controls`: first, last, min, max, whether constant, black levels). Taken from frame metadata only, never from the request. | `FrameMeta`, `ControlTracker` | — |
| 6 | Every still is appended to `captures.jsonl` (size, SHA-256, orientation, MLA block, alignment) before its sidecar is written, so a lost or emptied sidecar leaves a record. A failed save renames its stub to `*.FAILED`, and is listed in `state()` and `save_failures.json`. | `SessionWriter` | **Cause of the zero-byte right stills is not established.** Image and sidecar both passed the write-time size check, so they were emptied afterwards. The data folder sits under OneDrive on the desktop; that is a candidate, not a finding. |
| 7 | (a) Leading and trailing drops are now written as `edge_gaps` and counted, and the reader counts them: these are the likely source of the 3 "unaccounted" frames per head. (b) A failed arm writes `recording.aborted.json` with the reason; arm writes `recording.intent.json`; disarming before Start journals a stop reason. (c) `integrity.json` records file sizes when the recorder finishes. (d) `trilobite-verify PATH` checks sizes, journals, sidecars and the ledger, and with `--write-checksums` / `--checksums` verifies a copy. (e) The reader marks a head as not agreeing when a chunk is truncated. | `recording/provenance.py`, `verify.py`, `reader.py` | **Drop ceiling:** all four recordings stopped at 11–13 % drops against a 10 % ceiling. That is disk throughput or frame rate, not metadata. Run Measure on the target and lower the rate or format before recording. |

Not confirmed from the code alone: that the 3 unaccounted frames per head were
all edge drops (the pilot data were not available to me), and what truncated
`rec_right_00002.npy`. `trilobite-verify` on the rig before unplugging, and on
the desktop after copying, will locate where a file changes size.

Before the next session: run `pytest`, re-align and confirm both grids, run
`trilobite-verify` on a short test recording, then record.
