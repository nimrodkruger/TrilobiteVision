"""The recorder fixes for docs/recording-metadata-issues.md (pilot, 2026-10-22).

One group of tests per issue in that document, each written against the
failure the pilot actually showed rather than against the fix:

  1  video journals carried no MLA or crop snapshot
  2  journal orientation 0 degrees against a configuration at 90
  3  the MLA alignment was unverified after a sensor change and nothing said so
  4  session.json was read as if it described the recordings
  5  exposure and gain were absent from the video journals
  6  right-hand stills were zero bytes, with nothing to say what they were
  7  a recording with no journal, a chunk shorter than its index, and a journal
     that counted no unaccounted frames while the files showed several
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
import pytest

from trilobite.app import Application
from trilobite.config import AppConfig, CameraConfig, StageConfig, StorageConfig
from trilobite.recording import provenance
from trilobite.recording.buffer import FrameMeta, PrefaultFailed
from trilobite.recording.continuous import ContinuousRecorder
from trilobite.recording.ladder import RAW16, Plan
from trilobite.recording.manager import RecordingManager, meta_from_frame
from trilobite.recording.reader import open_recording
from trilobite.storage.ledger import LEDGER_NAME
from trilobite.storage.writer import SessionWriter
from trilobite.types import Frame
from trilobite.verify import main as verify_main
from trilobite.verify import verify_path

W, H = 32, 24


# -- fixtures ---------------------------------------------------------------


@pytest.fixture
def writer(tmp_path):
    cfg = StorageConfig(root=str(tmp_path / "internal"), chunk_frames=4,
                        write_block_frames=2, reserve_mb=1, internal_reserve_mb=1)
    w = SessionWriter(cfg, tmp_path / "internal")
    stick = tmp_path / "stick"
    stick.mkdir()
    w.retarget(stick)
    return w


def plan(heads=("left", "right")):
    return Plan(fmt=RAW16, fps=30.0, heads=heads, width=W, height=H)


def meta(seq, **kw):
    return FrameMeta(seq=seq, t_mono=seq / 30.0, t_wall=1e9 + seq / 30.0,
                     sensor_timestamp=seq * 33_333_333, validity="science", **kw)


def pixels(v=1):
    return np.full((H, W), v, dtype=np.uint16)


def _drain(rec, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if all(h.stored + h.dropped >= h.exposed for h in rec.heads.values()):
            return
        time.sleep(0.01)


GRID = {"stage": "mla", "enabled": True, "pitch_px": 105.5, "rotation_deg": -2.6,
        "offset_x": 4.0, "offset_y": -3.0, "crop_scale": 0.8,
        "reference_width": 1456, "reference_height": 1088,
        "reference_rotate_deg": 90}


def make_manager(writer, *, orientation=None, snapshot=None, gate=None,
                 live=None):
    m = RecordingManager(writer.cfg, writer)
    caps = {"reducible_to_eight": True, "packed_available": False, "measured": True}
    for cam in ("left", "right"):
        m.register(cam, dict(caps), W, H, 30.0,
                   orientation=orientation or {"rotate_deg": 0})
    if snapshot is not False:
        m.snapshot_provider = snapshot or (lambda cam: {
            "cam_id": cam, "orientation": {"rotate_deg": 90},
            "mla": dict(GRID), "controls_requested": {"ExposureTime": 16000},
            "alignment": {"needs_realignment": False}})
    if live is not None:
        m.orientation_provider = live
    if gate is not None:
        m.alignment_gate = gate
    return m


def run_recording(m, frames=6):
    m.arm_continuous("raw16", 30.0)
    m.start_continuous()
    for n in range(1, frames + 1):
        for cam in ("left", "right"):
            m.continuous.offer(cam, pixels(n), meta(n))
    _drain(m.continuous)
    return m.stop_continuous()


# -- 1: the MLA / crop snapshot ---------------------------------------------


def test_the_journal_carries_a_per_head_mla_snapshot_captured_at_arm(writer):
    out = run_recording(make_manager(writer))
    geo = out["geometry"]
    assert geo["captured_at"] == "arm"
    for cam in ("left", "right"):
        mla = geo["heads"][cam]["mla"]
        # Pitch, rotation, offsets, crop scale and the reference frame.
        for key in ("pitch_px", "rotation_deg", "offset_x", "offset_y",
                    "crop_scale", "reference_width", "reference_height",
                    "reference_rotate_deg"):
            assert key in mla, key
        assert mla["pitch_px"] == 105.5
    on_disk = json.loads((Path(out["directory"]) / "recording.json").read_text())
    assert on_disk["geometry"]["heads"]["left"]["mla"]["crop_scale"] == 0.8


def test_a_second_snapshot_at_start_records_what_moved_since_arm(writer):
    state = {"pitch": 105.5}

    def snap(cam):
        return {"cam_id": cam, "orientation": {"rotate_deg": 90},
                "mla": {**GRID, "pitch_px": state["pitch"]}}

    m = make_manager(writer, snapshot=snap)
    m.arm_continuous("raw16", 30.0)
    state["pitch"] = 102.0               # the operator touches the grid
    # Start needs a live loop per head; drive it the way the suite does.
    m.attach_loop("left"), m.attach_loop("right")
    import threading

    def feed():
        n = 0
        while m.continuous.state != "recording" and n < 400:
            time.sleep(0.005)
            n += 1
        for k in range(1, 4):
            for cam in ("left", "right"):
                m.offer(cam, pixels(k), type("F", (), {
                    "seq": k, "t_mono": k / 30, "t_wall": 1e9 + k / 30,
                    "validity": "science", "meta": {}, "cam_id": cam})())
    t = threading.Thread(target=feed)
    t.start()
    m.start_continuous(wait_s=3.0)
    t.join()
    out = m.stop_continuous()
    assert out["geometry_at_start"]["captured_at"] == "start"
    assert out["geometry_at_start"]["changed_since_arm"] == {
        "left": ["mla"], "right": ["mla"]}


# -- 2: orientation ---------------------------------------------------------


def test_the_journal_states_the_orientation_in_force_not_the_open_time_one(writer):
    """The pilot signature: registered at open with 0, configured 90 since."""
    live = {"orientation": {"rotate_deg": 90, "flip_horizontal": False,
                            "flip_vertical": False},
            "width": W, "height": H, "oriented": False}
    m = make_manager(writer, orientation={"rotate_deg": 0},
                     live=lambda cam: dict(live))
    out = run_recording(m)
    assert out["plan"]["orientation"]["left"]["rotate_deg"] == 90
    assert out["plan"]["orientation"]["right"]["rotate_deg"] == 90
    # Pixels are still native sensor frames, and the journal says so: the
    # orientation is recorded even though it was not applied.
    assert out["plan"]["pixels_oriented"] is False


def test_the_plan_orientation_is_checked_against_the_configured_one(writer):
    m = make_manager(writer, orientation={"rotate_deg": 0})   # no live provider
    out = run_recording(m)
    head = out["geometry"]["heads"]["left"]
    assert head["orientation"] == {"rotate_deg": 90}
    assert head["plan_orientation_matches_configured"] is False


def test_the_registered_orientation_is_not_changed_under_a_running_recording(writer):
    m = make_manager(writer)
    m.arm_continuous("raw16", 30.0)
    assert m.update_geometry("left", {"rotate_deg": 270}, W, H, False) is False
    m.stop_continuous()


# -- 3: the unverified alignment --------------------------------------------


def test_recording_is_refused_while_the_alignment_is_flagged(writer):
    m = make_manager(writer, gate=lambda heads: [
        "left: the sensor changed since this alignment was saved"])
    with pytest.raises(RuntimeError, match="alignment has not been verified"):
        m.arm_continuous("raw16", 30.0)
    with pytest.raises(RuntimeError, match="alignment has not been verified"):
        m.arm_burst("raw16", 30.0, frames=4)
    assert m.continuous.state == "idle"


def test_the_override_is_per_call_and_the_journal_says_it_was_used(writer):
    m = make_manager(writer, gate=lambda heads: ["left: unverified"])
    m.arm_continuous("raw16", 30.0, allow_unverified_alignment=True)
    m.start_continuous.__self__.continuous.start()
    m.continuous.offer("left", pixels(), meta(1))
    out = m.stop_continuous()
    assert out["alignment_gate"] == {
        "blocked": True, "reasons": ["left: unverified"], "overridden": True}
    # Not remembered: the next arm is refused again.
    with pytest.raises(RuntimeError):
        m.arm_continuous("raw16", 30.0)


# -- 4: session.json --------------------------------------------------------


def test_every_journal_says_session_json_is_initial_state_only(writer):
    out = run_recording(make_manager(writer))
    assert out["session_json_is_initial_state_only"] is True


# -- 5: exposure and gain ---------------------------------------------------


def test_effective_controls_are_summarised_per_head_and_listed_per_frame(writer):
    m = make_manager(writer)
    m.arm_continuous("raw16", 30.0)
    m.continuous.start()
    gains = [1.0, 1.0, 4.95, 4.95]
    for n, g in enumerate(gains, 1):
        for cam in ("left", "right"):
            m.continuous.offer(cam, pixels(n), meta(
                n, exposure_time=16000, analogue_gain=g, digital_gain=1.0,
                black_levels=(4096, 4096, 4096, 4096)))
    _drain(m.continuous)
    out = m.stop_continuous()

    ctl = out["heads"]["left"]["effective_controls"]
    assert ctl["source"].startswith("frame metadata")
    assert ctl["first"]["AnalogueGain"] == 1.0 and ctl["last"]["AnalogueGain"] == 4.95
    assert ctl["constant"] == {"ExposureTime": True, "AnalogueGain": False,
                               "DigitalGain": True}
    assert ctl["sensor_black_levels"] == [4096, 4096, 4096, 4096]

    idx = next((Path(out["directory"]) / "left").glob("*.index.json"))
    frames = json.loads(idx.read_text())["frames"]
    assert [f["AnalogueGain"] for f in frames] == gains
    assert all(f["ExposureTime"] == 16000 for f in frames)


def test_a_control_the_driver_did_not_report_is_absent_not_filled_in(writer):
    m = make_manager(writer)
    out = run_recording(m)
    ctl = out["heads"]["left"]["effective_controls"]
    assert ctl["frames_reporting"] == {"ExposureTime": 0, "AnalogueGain": 0,
                                       "DigitalGain": 0}
    assert ctl["first"] == {}


def test_meta_from_frame_reads_the_names_the_still_sidecars_use():
    f = _frame("left", seq=3)
    f.meta.update({"AnalogueGain": 4.95, "DigitalGain": 1.0,
                   "SensorBlackLevels": (4096,) * 4})
    fm = meta_from_frame(f)
    assert (fm.exposure_time, fm.analogue_gain, fm.digital_gain) == (16000, 4.95, 1.0)
    assert fm.black_levels == (4096, 4096, 4096, 4096)


# -- 6: stills --------------------------------------------------------------


def _frame(cam="right", seq=1):
    return Frame(data=np.arange(H * W, dtype=np.uint16).reshape(H, W), seq=seq,
                 t_mono=1.0, t_wall=time.time(), space="raw",
                 meta={"ExposureTime": 16000}, cam_id=cam)


def test_a_saved_still_is_in_the_ledger_with_its_size_hash_and_geometry(tmp_path):
    cfg = StorageConfig(root=str(tmp_path / "i"), reserve_mb=1, internal_reserve_mb=1)
    w = SessionWriter(cfg, tmp_path / "i")
    out = w.save_still(_frame(), camera_info={"rotate_deg": 90}, tag="raw",
                       alignment={"needs_realignment": True, "reasons": ["x"]})
    rows = [json.loads(line) for line in
            (w.session_dir / LEDGER_NAME).read_text().splitlines()]
    assert [r["stage"] for r in rows] == ["image", "sidecar"]
    assert rows[0]["bytes"] == Path(out["image"]).stat().st_size
    assert len(rows[0]["sha256"]) == 64
    assert rows[0]["orientation"] == {"rotate_deg": 90}
    assert rows[0]["alignment"]["needs_realignment"] is True
    side = json.loads(Path(out["metadata"]).read_text())
    assert side["acquisition"]["alignment"]["reasons"] == ["x"]


def test_a_failed_still_leaves_no_zero_byte_file_named_like_data(tmp_path, monkeypatch):
    """The stub is set aside and the failure is on record, in state() and on
    disk, so the operator and the next person to open the folder both see it."""
    import trilobite.storage.writer as wm

    cfg = StorageConfig(root=str(tmp_path / "i"), reserve_mb=1, internal_reserve_mb=1)
    w = SessionWriter(cfg, tmp_path / "i")

    real = wm.write_durably

    def empty_write(path, payload):
        if str(path).endswith(".npy"):
            Path(path).write_bytes(b"")        # the device accepted and stored nothing
            return 0
        return real(path, payload)
    monkeypatch.setattr(wm, "write_durably", empty_write)
    with pytest.raises(OSError):
        w.save_still(_frame(), tag="raw")

    cam_dir = w.session_dir / "right"
    assert not list(cam_dir.glob("*.npy"))
    assert list(cam_dir.glob("*.npy.FAILED"))
    assert w.state()["save_failures"] == 1
    on_disk = json.loads((w.session_dir / "save_failures.json").read_text())
    assert on_disk[0]["cam_id"] == "right"
    assert on_disk[0]["stubs_renamed"]


# -- 7: integrity -----------------------------------------------------------


def test_leading_and_trailing_drops_are_named_not_unaccounted(writer):
    """The pilot's three-per-head: dropped before the first stored frame and
    after the last, where no interior gap interval can hold them."""
    rec = ContinuousRecorder(writer.cfg, writer)
    rec.arm(plan(heads=("left",)), slots=8)
    rec.start()
    head = rec.heads["left"]
    real = head.ring.acquire
    drop = {1, 2, 3, 10, 11}                   # leading 1-3, trailing 10-11
    head.ring.acquire = lambda: None if head.exposed in drop else real()
    for n in range(1, 12):
        rec.offer("left", pixels(n), meta(n))
    _drain(rec)
    out = rec.stop()

    h = out["heads"]["left"]
    assert [g["kind"] for g in h["edge_gaps"]] == ["leading", "trailing"]
    assert h["dropped_at_edges"] == 5
    assert h["unaccounted_from_index"] == 0
    assert out["totals"]["frames_dropped_at_edges"] == 5
    assert out["every_frame_accounted"] is True

    # And a reader recomputing from the files agrees, which is the criterion.
    acc = open_recording(Path(out["directory"])).accounting()
    assert acc["heads"]["left"]["leading_dropped"] == 3
    assert acc["heads"]["left"]["trailing_dropped"] == 2
    assert acc["unaccounted"] == 0 and acc["agrees"] is True


def test_the_reader_still_reports_unaccounted_frames_that_are_not_at_the_edges(writer):
    rec = ContinuousRecorder(writer.cfg, writer)
    rec.arm(plan(heads=("left",)), slots=8)
    rec.start()
    for n in range(1, 7):
        rec.offer("left", pixels(n), meta(n))
    _drain(rec)
    out = rec.stop()
    jpath = Path(out["directory"]) / "recording.json"
    j = json.loads(jpath.read_text())
    j["heads"]["left"]["frames_exposed"] += 4          # a claim the files cannot back
    jpath.write_text(json.dumps(j))
    acc = open_recording(Path(out["directory"])).accounting()
    assert acc["unaccounted"] == 4 and acc["agrees"] is False


def test_a_failed_arm_leaves_a_directory_that_says_why(writer, monkeypatch):
    """left/ and right/ empty and no journal: the prefault failed after the
    folders existed."""
    import trilobite.recording.continuous as cm

    def boom(self):
        raise PrefaultFailed("not enough memory to commit")
    monkeypatch.setattr(cm.SlotRing, "prefault", boom)
    rec = ContinuousRecorder(writer.cfg, writer)
    with pytest.raises(PrefaultFailed):
        rec.arm(plan(), slots=4)

    root = next(Path(writer.session_dir).glob("rec_*"))
    assert not (root / "recording.json").exists()
    why = json.loads((root / provenance.ABORT_NAME).read_text())
    assert why["stage"] == "arm" and "not enough memory" in why["reason"]
    assert (root / provenance.INTENT_NAME).exists()


def test_disarming_before_start_is_a_journalled_stop_with_a_reason(writer):
    rec = ContinuousRecorder(writer.cfg, writer)
    rec.arm(plan(heads=("left",)), slots=4)
    out = rec.stop()
    assert out["stop_reason"] == "stopped by operator (before Start)"
    assert (Path(out["directory"]) / "recording.json").exists()


def test_the_recorder_leaves_an_integrity_manifest_of_sizes(writer):
    out = run_recording(make_manager(writer))
    manifest = json.loads((Path(out["directory"]) / provenance.INTEGRITY_NAME).read_text())
    files = manifest["files"]
    chunk = next(k for k in files if k.endswith(".npy"))
    assert files[chunk]["bytes"] == files[chunk]["header_implies_bytes"]
    assert "recording.json" in files


# -- the verifier -----------------------------------------------------------


def _session_with_one_recording(writer):
    out = run_recording(make_manager(writer))
    return Path(writer.session_dir), Path(out["directory"])


def test_verify_passes_a_clean_session(writer):
    session, _ = _session_with_one_recording(writer)
    # A session with no stills and no manifest reports the manifest; that is the
    # only finding, and it is about the session, not the recording.
    report = verify_path(session)
    rec = [v for k, v in report.items() if "stills" not in k]
    assert rec == [[]]


def test_verify_finds_a_chunk_that_came_up_short_after_the_recorder_finished(writer):
    session, rec = _session_with_one_recording(writer)
    chunk = next((rec / "right").glob("*.npy"))
    data = chunk.read_bytes()
    chunk.write_bytes(data[: len(data) - 3 * W * H * 2 - 7])      # a short copy
    problems = verify_path(session)[rec.name]
    assert any("truncated" in p for p in problems)
    assert any("now" in p and "recorder left it" in p for p in problems)


def test_verify_finds_zero_byte_stills_and_a_missing_journal(tmp_path, writer):
    session = Path(writer.session_dir)
    w2 = writer
    out = w2.save_still(_frame(), tag="raw")
    Path(out["image"]).write_bytes(b"")                  # emptied afterwards
    Path(out["metadata"]).write_bytes(b"")
    orphan = session / "rec_20261022_163131_raw16_20fps"
    (orphan / "left").mkdir(parents=True)
    (orphan / "right").mkdir()
    provenance.mark_aborted(orphan, "PrefaultFailed: x", stage="arm")

    report = verify_path(session)
    stills = next(v for k, v in report.items() if "stills" in k)
    assert any("zero bytes" in p for p in stills)
    assert any("sidecar is zero bytes" in p for p in stills)
    assert any("now" in p and "when saved" in p for p in stills)
    assert any("no recording.json" in p and "PrefaultFailed" in p
               for p in report[orphan.name])
    assert verify_main([str(session)]) == 1


def test_checksums_catch_a_same_size_corruption(writer):
    session, rec = _session_with_one_recording(writer)
    assert verify_main([str(rec), "--write-checksums"]) in (0, 1)
    chunk = next((rec / "left").glob("*.npy"))
    raw = bytearray(chunk.read_bytes())
    raw[-1] ^= 0xFF
    chunk.write_bytes(bytes(raw))
    problems = verify_path(rec, checksums=True)[rec.name]
    assert any("content differs" in p for p in problems)


# -- the application: orientation after restore, and the alignment gate -----


def _cam(cam_id, rotate=0):
    return CameraConfig(
        cam_id=cam_id, backend="synthetic", fps=20.0, full_resolution=(128, 96),
        preview_resolution=(64, 48), rotate_deg=rotate, synthetic_drift_px=0.0,
        pipeline=[StageConfig(type="stats", name="stats"),
                  StageConfig(type="mla_grid_overlay", name="mla")])


def _app(tmp_path, state_path=None, restore=False):
    ext = tmp_path / "stick"
    ext.mkdir(parents=True, exist_ok=True)
    app = Application(
        AppConfig(storage=StorageConfig(root=str(tmp_path / "internal"),
                                        chunk_frames=8, write_block_frames=2,
                                        reserve_mb=1, internal_reserve_mb=1,
                                        recording_preview_fps=2.0),
                  cameras=[_cam("left"), _cam("right")],
                  server={"preview_fps": 10.0}),
        state_path=state_path, restore=restore)
    return app, ext


def test_a_restored_rotation_reaches_the_journal(tmp_path):
    """The pilot, end to end: YAML says 0, the saved state says 90."""
    state = tmp_path / "state.json"
    from trilobite.state import SCHEMA_VERSION
    state.write_text(json.dumps({
        "schema": SCHEMA_VERSION,
        "cameras": {c: {"orientation": {"rotate_deg": 90,
                                        "flip_horizontal": False,
                                        "flip_vertical": False}}
                    for c in ("left", "right")}}))
    app, ext = _app(tmp_path, state, restore=True)
    app.start()
    try:
        app.writer.retarget(ext)
        assert app.cameras["left"].cfg.rotate_deg == 90
        app.recording.arm_continuous("raw16", 20.0)
        app.recording.start_continuous()
        time.sleep(1.0)
        out = app.recording.stop_continuous()
    finally:
        app.stop()
    assert out["plan"]["orientation"]["left"]["rotate_deg"] == 90
    assert out["plan"]["orientation"]["right"]["rotate_deg"] == 90
    geo = out["geometry"]["heads"]["left"]
    assert geo["plan_orientation_matches_configured"] is True
    assert geo["mla"] is not None and "pitch_px" in geo["mla"]
    assert "reference_rotate_deg" in geo["mla"]


def test_turning_a_camera_after_start_reaches_the_next_recording(tmp_path):
    app, ext = _app(tmp_path)
    app.start()
    try:
        app.writer.retarget(ext)
        app.cameras["left"].cfg.rotate_deg = 270
        assert app.cameras["left"].refresh_recorder_geometry() is True
        out = None
        app.recording.arm_continuous("raw16", 20.0)
        app.recording.start_continuous()
        time.sleep(0.8)
        out = app.recording.stop_continuous()
    finally:
        app.stop()
    assert out["plan"]["orientation"]["left"]["rotate_deg"] == 270


def test_a_flagged_alignment_gates_recording_until_the_operator_confirms(tmp_path):
    app, ext = _app(tmp_path)
    app.start()
    try:
        app.writer.retarget(ext)
        left = app.cameras["left"]
        left.flag_alignment(["the sensor changed; the saved alignment was not restored"])
        with pytest.raises(RuntimeError, match="alignment has not been verified"):
            app.recording.arm_continuous("raw16", 20.0)
        # Editing the grid is a PARTIAL re-alignment and does not clear the flag.
        left.mla_stage().params.pitch_px = 105.5
        assert left.alignment_record()["grid_edited_since_flag"] is True
        assert left.alignment_record()["needs_realignment"] is True
        with pytest.raises(RuntimeError):
            app.recording.arm_continuous("raw16", 20.0)
        # Stills are not refused -- the operator needs them to re-align -- but
        # they say so.
        still = left.capture_still(raw=True, tag="raw")
        assert still["acquisition"]["alignment"]["needs_realignment"] is True

        left.confirm_alignment("checked against the flat field")
        app.recording.arm_continuous("raw16", 20.0)
        app.recording.start_continuous()
        time.sleep(0.6)
        out = app.recording.stop_continuous()
    finally:
        app.stop()
    head = out["geometry"]["heads"]["left"]["alignment"]
    assert head["needs_realignment"] is False
    assert head["confirmed_note"] == "checked against the flat field"
    assert out["alignment_gate"]["blocked"] is False


def test_the_flag_survives_a_restart_through_the_state_file(tmp_path):
    from trilobite.app import Application as _  # noqa: F401
    app, _ext = _app(tmp_path)
    app.start()
    try:
        app.cameras["left"].flag_alignment(["unverified after sensor change"])
        saved = app.cameras["left"].state_snapshot()
    finally:
        app.stop()
    app2, _ext2 = _app(tmp_path / "again")
    app2.start()
    try:
        assert app2.cameras["left"].alignment_unverified == []
        app2.cameras["left"].apply_state(saved)
        assert app2.cameras["left"].alignment_unverified == [
            "unverified after sensor change"]
    finally:
        app2.stop()


def test_session_json_is_labelled_as_the_initial_state(tmp_path):
    app, _ext = _app(tmp_path)
    app.start()
    try:
        manifest = json.loads((app.writer.session_dir / "session.json").read_text())
    finally:
        app.stop()
    assert manifest["snapshot"] == "initial state at start-up"
    assert manifest["valid_for_recording_settings"] is False
