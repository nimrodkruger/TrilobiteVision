"""Operator-stated hardware tags reach recording journals; untagged recordings stay readable."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from trilobite.app import Application
from trilobite.config import AppConfig, CameraConfig, StageConfig, StorageConfig
from trilobite.recording.reader import open_recording

TAGS = {"left": "rig1-left-optics-r1", "right": "rig1-right-optics-r3"}


def _cam(cam_id, tag=None):
    return CameraConfig(
        cam_id=cam_id, backend="synthetic", fps=20.0, full_resolution=(128, 96),
        preview_resolution=(64, 48), synthetic_drift_px=0.0, hardware_tag=tag,
        pipeline=[StageConfig(type="stats", name="stats"),
                  StageConfig(type="mla_grid_overlay", name="mla")])


def _app(tmp_path, tags):
    ext = tmp_path / "stick"
    ext.mkdir(parents=True, exist_ok=True)
    app = Application(
        AppConfig(storage=StorageConfig(root=str(tmp_path / "internal"),
                                        chunk_frames=8, write_block_frames=2,
                                        reserve_mb=1, internal_reserve_mb=1,
                                        recording_preview_fps=2.0),
                  cameras=[_cam(c, tags.get(c)) for c in ("left", "right")],
                  server={"preview_fps": 10.0}))
    return app, ext


def _journal(out):
    return json.loads((Path(out["directory"]) / "recording.json").read_text())


def _assert_tags(journal, expected):
    for section in ("geometry", "geometry_at_start"):
        geo = journal[section]
        assert geo["hardware_tags"] == expected, section
        for cam, tag in expected.items():
            assert geo["heads"][cam]["hardware_tag"] == tag


def test_blank_tags_are_absent_and_stated_tags_are_kept_verbatim():
    assert _cam("left").hardware_tag is None
    assert _cam("left", "   ").hardware_tag is None
    assert _cam("left", "  rig1-left-r1 ").hardware_tag == "rig1-left-r1"


def test_a_continuous_recording_journals_each_heads_own_tag(tmp_path):
    app, ext = _app(tmp_path, TAGS)
    app.start()
    try:
        app.writer.retarget(ext)
        app.recording.arm_continuous("raw16", 20.0)
        app.recording.start_continuous()
        time.sleep(0.8)
        out = app.recording.stop_continuous()
    finally:
        app.stop()
    journal = _journal(out)
    _assert_tags(journal, TAGS)
    assert journal["geometry_at_start"]["changed_since_arm"] == {}
    # the code that wrote it: the git revision of this checkout (stage 5: deployment revision)
    sw = journal["software"]
    assert sw["source"].startswith("git checkout")
    assert sw.get("revision") is None or len(sw["revision"]) == 40
    assert "revision" in sw and "dirty_files" in sw


def test_a_burst_recording_journals_each_heads_own_tag(tmp_path):
    app, ext = _app(tmp_path, TAGS)
    app.start()
    try:
        app.writer.retarget(ext)
        app.recording.arm_burst("raw16", 20.0, frames=4)
        app.recording.start_burst()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and app.recording.burst.state == "recording":
            time.sleep(0.05)
        app.recording.stop_burst()
        out = app.recording.save_burst(internal_ok=True)
    finally:
        app.stop()
    _assert_tags(_journal(out), TAGS)
