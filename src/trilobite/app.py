"""Wiring. One CameraRuntime per camera, an Application that owns them all.

The capture thread does exactly three things: read a frame, run the pipeline,
publish to the bus. It never encodes, never writes to disk, never touches the
network. Everything expensive happens on a consumer thread, so preview or
storage problems cannot perturb capture timing.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import net
from .acquisition import (
    CONTROL_DEADLINE_S,
    STILL_DEADLINE_S,
    CameraOwner,
)
from .bus import LatestFrame
from .calibration import (
    CalibrationSettings,
    DerivedOptics,
    camera_pitch,
    readiness_report,
)
from .cameras.base import CameraSource
from .cameras.registry import build_camera
from .config import AppConfig, CameraConfig
from .health import host_health
from .optics.orientation import Orientation
from .processing.pipeline import Pipeline
from .recording.manager import RecordingManager
from .state import StateStore
from .storage.writer import SessionWriter
from .types import DIAGNOSTIC, Frame

log = logging.getLogger(__name__)


def _round_or_none(v: float | None, places: int = 2) -> float | None:
    """Round, but keep None meaning "never happened" rather than "zero ago"."""
    return None if v is None else round(v, places)


class RateMeter:
    """Rolling frame-rate estimate over a short window, that goes to zero.

    The going-to-zero is the point, and it was missing. The estimate was
    computed from the last N samples with no reference to the present, so a
    camera that stopped an hour ago went on reporting the rate it had when it
    stopped -- for as long as the process lived. The dashboard showed 12 fps
    next to a frozen image, which is a worse answer than showing nothing: it
    actively argues the rig is fine.

    `stale_after` is generous on purpose. It has to be longer than the slowest
    legitimate gap -- a 1 Hz source, a paused pipeline -- or the number would
    flicker to zero during ordinary operation and be ignored thereafter.
    """

    def __init__(self, window: int = 60, stale_after: float = 3.0) -> None:
        self._t = deque(maxlen=window)
        self._stale_after = stale_after

    def tick(self) -> None:
        self._t.append(time.monotonic())

    @property
    def fps(self) -> float:
        if len(self._t) < 2:
            return 0.0
        if time.monotonic() - self._t[-1] > self._stale_after:
            return 0.0
        span = self._t[-1] - self._t[0]
        return (len(self._t) - 1) / span if span > 0 else 0.0

    @property
    def last(self) -> float | None:
        """`time.monotonic()` of the most recent tick, or None."""
        return self._t[-1] if self._t else None

    @property
    def age(self) -> float | None:
        """Seconds since the most recent tick. None if there has never been one."""
        return None if not self._t else time.monotonic() - self._t[-1]


def _identity_differences(saved: dict[str, Any],
                          live: dict[str, Any]) -> list[str]:
    """Which identity fields disagree, in words. Empty means "same sensor".

    Absence is not a difference: a state file written before this field
    existed has no identity at all, and refusing to restore it would break
    every existing rig for nothing. Same for a field one side could not
    establish -- `None` compares equal to anything, deliberately, because
    "unknown" is not evidence of a change.

    A field that both sides state and that differs IS a difference, and the
    conservative direction is the right one here: the cost of a false positive
    is re-aligning a grid, and the cost of a false negative is a calibration
    that silently describes the wrong sensor.
    """
    if not saved or not live:
        return []
    out: list[str] = []
    # `full_resolution` is NOT compared: it is post-orientation, so a saved
    # rotation would read as a sensor change. `frame_shape` is the same
    # information with the rotation taken out.
    for key in ("model", "frame_shape", "mono", "raw_format",
                "sample_bits", "pixel_pitch_mm"):
        was, now = saved.get(key), live.get(key)
        if was in (None, "", []) or now in (None, "", []):
            continue
        if was != now:
            out.append(f"{key} was {was!r}, now {now!r}")
    return out


class CameraRuntime:
    """A camera, its preview pipeline, its capture thread and its output slot."""

    def __init__(
        self,
        cfg: CameraConfig,
        writer: SessionWriter,
        process_fps: float | None = None,
    ) -> None:
        self.cfg = cfg
        self.cam_id = cfg.cam_id
        # How often the PIPELINE runs, which is not how often the sensor is
        # read. See CameraConfig.process_fps: the per-camera setting wins, then
        # the server's preview rate (the only rate anything consumes); 0 or
        # None anywhere in that chain means "every frame", the old behaviour.
        rate = cfg.process_fps if cfg.process_fps is not None else process_fps
        self.process_interval = 1.0 / rate if rate and rate > 0 else 0.0
        self.skipped = 0
        self.label = cfg.label or cfg.cam_id.replace("_", " ").title()
        self.source: CameraSource = build_camera(cfg)
        self.pipeline = Pipeline.from_config(cfg.pipeline)
        self.bind_pipeline()
        self.preview = LatestFrame()
        self.writer = writer
        # Two meters, because two different things are being asked about.
        # `rate` counts frames the PIPELINE produced -- what the browser sees.
        # `acquired` counts frames taken from the SENSOR, including the ones
        # the rate cap released without decoding. Reporting the configured fps
        # as the sensor rate, which is what status did before, answers "what
        # did you ask for" while looking like an answer to "what is happening".
        self.rate = RateMeter()
        self.acquired = RateMeter()
        self.errors = 0
        self.last_error: str | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        # The single owner of `self.source`. Every call that reaches the SDK
        # goes through it; see acquisition.py for why serialising with a mutex
        # was not the same thing. Replaces the old `_capture_lock`, which made
        # two threads take turns rather than making one responsible.
        self.owner = CameraOwner(self.cam_id)
        # Snapshotted at open, on the one thread that exists at that moment, so
        # the UI can ask for it without a round-trip through the queue. It is
        # a property of the configuration and does not change while running.
        self._control_spec: dict[str, dict[str, Any]] = {}
        # Set by the Application once, after construction. None means this
        # runtime cannot record, which is the correct state for a camera
        # constructed on its own in a test.
        self.recorder: Any = None
        # Published preview frames while recording, at their own much lower
        # rate: the browser cap competes for the same cores as the JPEG encode
        # and the write path, and a preview frame is never worth a recorded
        # frame.
        self._rec_preview_due = 0.0
        self.recorded = 0
        self.record_dropped = 0
        # 'running' | 'stopped' | 'failed-stop'. The third is the one that
        # matters: a camera whose thread would not join is NOT stopped, and
        # closing it anyway races a thread that may be inside capture_request.
        self.lifecycle = "stopped"
        # Non-empty when saved state was written for a different sensor; see
        # apply_state. Surfaced in status() so it is visible rather than only
        # logged once at startup.
        self.sensor_changed: list[str] = []
        # Reasons the MLA alignment cannot be trusted, cleared only by an
        # explicit operator confirmation (`confirm_alignment`). Unlike
        # `sensor_changed` -- which is a note about what happened at start-up --
        # this one GATES recording, and it survives a restart: it is saved in
        # the state file, because the alignment is exactly as unverified after
        # the restart as before it.
        self.alignment_unverified: list[str] = []
        self.alignment_flagged_t: float | None = None
        self.alignment_confirmed_t: float | None = None
        self.alignment_confirmed_note: str | None = None
        self._flag_params: dict[str, Any] | None = None
        # start and stop are mutually exclusive. Two threads interleaving them
        # is how a second worker gets launched against a live source.
        self._lifecycle_lock = threading.RLock()

    # -- what the recorder is told about this head ----------------------

    def recorder_geometry(self) -> dict[str, Any]:
        """The frame this backend will actually hand the recorder, and the
        orientation CURRENTLY configured.

        The one place that knows both, so the registration at camera open, the
        re-registration after the saved state is restored, and the one after
        the operator turns the camera all say the same thing.

        The geometry recorded must be **the frame this backend's `read_raw`
        will actually deliver**: the sensor frame for picamera2 (it does not
        orient; see cameras/base.RawRead) and the post-rotation frame for the
        offline backends (they go through `capture_full`, which does).
        `oriented` says which, and the two have to be set together.
        """
        info = self.source.describe()
        w, h = info.full_resolution
        oriented = bool(self.source.records_oriented)
        if not oriented and self.source.quarter_turns % 2:
            # This backend hands the recorder UNORIENTED pixels, so the plan's
            # geometry must be the sensor's own frame. `full_resolution`
            # reports the POST-rotation size, so a quarter turn has to be
            # undone here or every chunk header would disagree with every
            # frame written into it. A backend that DOES orient is registered
            # at the post-rotation size as it stands, and the journal records
            # the transform as already applied.
            w, h = h, w
        return {"orientation": dict(self.source.orientation),
                "width": int(w), "height": int(h), "oriented": oriented}

    def refresh_recorder_geometry(self) -> bool:
        """Tell the recorder this head's orientation as it is NOW.

        `register` runs when the camera opens, which is before the saved state
        is restored and long before an operator may turn the camera. Left
        alone, every recording carried the open-time orientation: the journals
        of 22 October said 0 degrees on a rig the configuration and every still
        said was at 90.
        """
        if self.recorder is None or not self.source.is_open:
            return False
        return bool(self.recorder.update_geometry(
            self.cam_id, **self.recorder_geometry()))

    # -- the optics: snapshot and trust ----------------------------------

    def alignment_record(self) -> dict[str, Any]:
        """Whether the MLA alignment may be relied on, and why not."""
        mla = self.mla_stage()
        edited = None
        if self.alignment_unverified and self._flag_params is not None and mla is not None:
            now = mla.params.model_dump()
            edited = any(now.get(k) != self._flag_params.get(k)
                         for k in ("pitch_px", "rotation_deg", "offset_x", "offset_y"))
        return {
            "needs_realignment": bool(self.alignment_unverified),
            "reasons": list(self.alignment_unverified),
            "flagged_t": self.alignment_flagged_t,
            # A grid that has been touched since the flag is a PARTIAL
            # re-alignment. It is recorded as such and is still not verified.
            "grid_edited_since_flag": edited,
            "confirmed_t": self.alignment_confirmed_t,
            "confirmed_note": self.alignment_confirmed_note,
            "sensor_changed": list(self.sensor_changed),
        }

    def flag_alignment(self, reasons: list[str]) -> None:
        mla = self.mla_stage()
        self.alignment_unverified = list(reasons)
        self.alignment_flagged_t = time.time()
        self.alignment_confirmed_t = None
        self.alignment_confirmed_note = None
        self._flag_params = mla.params.model_dump() if mla is not None else None

    def confirm_alignment(self, note: str | None = None) -> dict[str, Any]:
        """The operator's statement that the grid has been checked against the
        imagery. Deliberately explicit: nothing the software can do on its own
        verifies an alignment, and editing the grid is not verification."""
        self.alignment_unverified = []
        self.alignment_confirmed_t = time.time()
        self.alignment_confirmed_note = (note or "").strip() or None
        self._flag_params = None
        return self.alignment_record()

    def geometry_snapshot(self) -> dict[str, Any]:
        """Everything about this head's optics that a recording is read against.

        Safe from the web thread: it reads configuration and stage parameters
        and touches no camera. Orientation is the CONFIGURED one, read live.
        """
        mla = self.mla_stage()
        out: dict[str, Any] = {
            "cam_id": self.cam_id,
            "orientation": dict(self.source.orientation),
            "pixels_oriented": bool(self.source.records_oriented),
            "mla": None,
            "alignment": self.alignment_record(),
            "controls_requested": self.source.requested_controls(),
            "fps_configured": float(self.cfg.fps),
        }
        if mla is not None:
            # The full parameter set -- pitch, rotation, offsets, crop scale and
            # the reference frame and orientation they were aligned under.
            out["mla"] = {"stage": getattr(mla, "name", None),
                          **mla.params.model_dump()}
        try:
            info = self.source.describe()
            out["sensor"] = {"model": str(info.model),
                             "full_resolution": list(info.full_resolution)}
        except Exception:                                  # noqa: BLE001
            pass
        return out

    # -- lifecycle ------------------------------------------------------

    def start(self) -> None:
        """Open the device and start the one thread allowed to touch it.

        **Refuses while a previous worker is still alive**, and that guard is
        the whole protection. Without it `start()` cleared the shared stop
        event and launched a second worker against the same source, so a camera
        that had just reported `failed-stop` could be restarted into exactly
        the two-consumer state that took the Pi down -- the failed-stop report
        protecting nothing at all. The Stage 3 review reproduced it:

            AFTER STOP failed-stop old thread alive True
            RESTART ALLOWED True both alive True lifecycle running

        Overlapping lifetimes are prohibited rather than tracked, which is why
        no generation counter is needed here.
        """
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError(
                    f"{self.cam_id}: a capture thread is still running "
                    f"(lifecycle {self.lifecycle!r}). Starting a second one "
                    f"would put two threads on one request pool, which is the "
                    f"failure this design exists to prevent. Stop it first; if "
                    f"stop reported failed-stop, the camera cannot be "
                    f"recovered in-process and the service must be restarted.")
            self._start_locked()

    def _start_locked(self) -> None:
        # Opened here, before the capture thread exists, so there is still
        # exactly one thread in the process touching this camera. That is why
        # open does not need to go through the queue -- the invariant holds by
        # construction rather than by enforcement.
        self.source.open()
        # From here on the source itself refuses calls from any other thread.
        # Bound after open, because open is legitimately off-owner.
        self.source.bind_owner(self.owner)
        self._control_spec = self.source.control_spec()
        # Snapshotted here, on the one thread that exists at this moment, for
        # the same reason as the control spec: the recording pre-flight needs
        # to know which raw formats this sensor offers, and the web thread must
        # not reach into a camera to find out. Sensor modes do not change while
        # the device is open.
        if self.recorder is not None:
            geo = self.recorder_geometry()
            caps = self.source.raw_capabilities()
            self.recorder.register(
                self.cam_id, caps,
                width=geo["width"], height=geo["height"], fps=float(self.cfg.fps),
                orientation=geo["orientation"], oriented=geo["oriented"],
                # What the samples MEAN, not just how many there are. Two
                # heads of the same size can differ in depth and alignment,
                # and one recording plan carries one of each.
                sample_bits=caps.get("delivered_bits"),
                alignment=str(getattr(self.cfg, "raw_alignment", "lsb")),
                mono=bool(self.source.describe().mono))
        # The MLA parameters are in SENSOR pixels, so the sensor frame has to be
        # declared before any of them mean anything -- here, once, from the
        # camera itself, rather than inferred from whatever frame arrives first.
        # A stored alignment expressed against some other frame (an old config
        # in preview pixels, or a changed sensor mode) is rebased now, once,
        # with a warning.
        mla = self.mla_stage()
        if mla is not None:
            w, h = self.source.describe().full_resolution
            mla.bind_sensor(int(w), int(h), Orientation.of(self.cfg))
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name=f"capture-{self.cam_id}", daemon=True
        )
        self._thread.start()
        self.lifecycle = "running"
        log.info("%s: capture thread started", self.cam_id)

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the loop, then close -- and only ever in that order.

        The old version joined with a timeout and closed the source regardless
        of whether the join succeeded. That is a `close()` racing a thread that
        may be inside `capture_request()`, which is a segfault rather than an
        error message.

        A join that times out is **failed-stop**, not stopped. The camera stays
        held and says so. A device an operator can see is still held beats a
        crash they cannot diagnose, and it is also the honest report: the
        thread really is still running.
        """
        with self._lifecycle_lock:
            self._stop_locked(timeout)

    def _stop_locked(self, timeout: float) -> None:
        self._stop.set()
        # Refuse queued work first, so a caller blocked on a still is told the
        # camera is going away instead of waiting out its deadline.
        self.owner.retire()
        if self._thread:
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                self.lifecycle = "failed-stop"
                self.last_error = (
                    f"capture thread did not stop within {timeout:.0f} s; the "
                    f"camera is still held and has NOT been closed")
                log.error("%s: %s", self.cam_id, self.last_error)
                return
        self.source.close()
        self.lifecycle = "stopped"
        # A closed camera cannot be recorded, so it must not appear in a plan's
        # heads. Leaving it registered would let a recording be armed for a
        # head that will never deliver a frame, which would read as a 100%
        # drop rate rather than as the configuration error it is.
        if self.recorder is not None:
            self.recorder.unregister(self.cam_id)
        log.info("%s: stopped", self.cam_id)

    def _run(self) -> None:
        """Read, process, publish -- with the middle step rate-limited.

        The sensor must be drained at its own rate: a picamera2 request left
        unreleased starves a four-deep pool and stalls capture. The *pipeline*
        need only run as often as something reads the result, which is the
        browser at `server.preview_fps`. Running it on every frame instead --
        stats, levels, the grid overlay and a ~3 ms presence map, twice over
        for two cameras -- is 60 passes a second on four cores that also have
        to encode JPEG and answer the web API, which is why editing a parameter
        felt slow while the preview itself looked fine.

        So a frame arriving early is released without being decoded, and the
        count of those is reported in status(): if `skipped` is not roughly
        (sensor fps - process fps) x uptime, the cap is not doing what it says.
        """
        self.owner.adopt()
        # Declared here rather than at `register`, because what the recording
        # start barrier needs to know is not "is this head configured" but "is
        # a loop actually turning that will reach the recording branch". Those
        # differ for exactly one frame at startup and for the whole lifetime of
        # a head whose thread died.
        if self.recorder is not None:
            self.recorder.attach_loop(self.cam_id)
        try:
            self._loop()
        finally:
            # Whatever ended the loop -- stop, or an exception that escaped the
            # per-iteration handler -- nothing else may now reach the camera
            # through this owner, and anything queued must be told.
            if self.recorder is not None:
                self.recorder.detach_loop(self.cam_id)
            self.owner.retire()

    def _loop(self) -> None:
        backoff = 0.1
        due = 0.0
        while not self._stop.is_set():
            try:
                # Serviced before the preview read, so a still takes the next
                # request rather than waiting a further frame period. Bounded,
                # because the sensor has to be drained at its own rate whatever
                # else is pending.
                self.owner.service()
                # Recording takes priority over the preview cap, and that
                # ordering is the policy: while armed, EVERY delivered frame is
                # offered to the recorder, and the preview is published from
                # the same request at its own much lower rate. `skip_preview`
                # releases frames without decoding them, which is exactly
                # wrong here -- a released frame is a lost frame.
                if (self.recorder is not None
                        and self.recorder.wants(self.cam_id)
                        and self._record_tick()):
                    continue
                if self.process_interval > 0:
                    now = time.monotonic()
                    if now < due:
                        self.source.skip_preview()
                        self.skipped += 1
                        # A skipped frame is still an exposure that arrived, so
                        # it counts towards the measured sensor cadence. Only
                        # counting processed frames would make the cap look
                        # like a stalling sensor.
                        self.acquired.tick()
                        continue
                    # Advance the deadline by exactly one interval rather than
                    # restarting it from now. 12 Hz does not divide 30 Hz, so a
                    # "now + interval" deadline always lands just after a frame
                    # and quantises down to 10 Hz; accumulating instead makes
                    # the gaps alternate 100/67 ms and the mean come out at the
                    # rate that was asked for. `max` drops the arrears after a
                    # stall, so recovery is not a burst.
                    due = max(now, due + self.process_interval)
                frame = self.source.read_preview()
                if frame is None:
                    time.sleep(0.05)
                    continue
                self.acquired.tick()
                frame = self.pipeline(frame)
                self.preview.publish(frame)
                self.rate.tick()
                backoff = 0.1
            except Exception as exc:
                self.errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("%s: capture loop error", self.cam_id)
                # Back off so a persistent hardware fault does not spin the CPU
                # while still recovering quickly from a transient one.
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 5.0)

    def _record_tick(self) -> bool:
        """Take one raw frame for the recorder. True if it was handled here.

        Returns False when the recorder turns out not to want frames after all
        (it stopped between the check and here), so the caller falls through to
        the ordinary preview path rather than losing a frame to a race.

        The preview published from this request is deliberately throttled hard
        and deliberately published from *this* request rather than taken
        separately: a second request per frame would double the camera access
        at the worst possible moment, and the preview is then not even the same
        exposure as the frame being recorded.
        """
        now = time.monotonic()
        # Two conditions, and they answer different questions: the clock says
        # whether a preview is due, the recorder says whether one is wanted at
        # all. It stops wanting them once the recording starts losing frames.
        want_preview = (now >= self._rec_preview_due
                        and self.recorder.wants_preview(self.cam_id))
        read = self.source.read_raw(with_preview=want_preview)
        if read is None:
            time.sleep(0.05)
            return True
        self.acquired.tick()

        # Three outcomes. `None` means the recording ended between the `wants`
        # check above and this call, so the frame was never part of it -- it is
        # NOT a drop, and counting it as one would put a phantom loss in the
        # one comparison that detects a real one. See RecordingManager.offer.
        kept = self.recorder.offer(self.cam_id, read.frame.data, read.frame)
        if kept is True:
            self.recorded += 1
        elif kept is False:
            self.record_dropped += 1

        if read.preview is not None:
            interval = 1.0 / max(self.cfg_recording_preview_fps, 0.1)
            self._rec_preview_due = now + interval
            # The pipeline still runs, so the overlays and levels the operator
            # uses to judge framing keep working -- but at 2 Hz rather than 12,
            # which is the point.
            try:
                self.preview.publish(self.pipeline(read.preview))
                self.rate.tick()
            except Exception:
                log.exception("%s: preview pipeline failed while recording",
                              self.cam_id)
        return True

    @property
    def cfg_recording_preview_fps(self) -> float:
        rec = self.recorder
        cfg = getattr(rec, "cfg", None)
        return float(getattr(cfg, "recording_preview_fps", 2.0) or 2.0)

    # -- actions --------------------------------------------------------

    def grab_still(self, raw: bool = True) -> Frame:
        """One full-resolution frame, taken by the owner thread.

        Split from the save deliberately. The camera work happens on the owner
        thread and the disk work does not: a write to a slow USB stick must
        never be holding an SDK request, and it must never be what a second
        capture is queued behind.
        """
        return self.owner.submit(
            "still", lambda: self.source.capture_full(raw=raw),
            STILL_DEADLINE_S,
        ).result

    def save_frame(self, frame: Frame, tag: str) -> dict[str, Any]:
        """Write a frame the owner already produced. Caller's thread.

        The processing record travels on the frame. Nothing here reads the live
        pipeline -- that was the Stage 4 bug, and it is why a raw capture used
        to be saved with a description of a pipeline it never entered. A frame
        that genuinely bypassed the pipeline gets a `bypass_record` saying so
        and naming the stages it went past.
        """
        if frame.processing is None:
            frame = replace(frame, processing=self.pipeline.bypass_record())
        return self.writer.save_still(
            frame,
            camera_info=self.source.describe().as_dict(),
            tag=tag,
            label=self.label,
            controls=self.source.requested_controls(),
            # Whether the grid in this sidecar can be relied on. A still taken
            # while the alignment is flagged is recorded, not refused -- the
            # operator needs stills to RE-align -- but it says so.
            alignment=self.alignment_record(),
        )

    def capture_still(self, raw: bool = True, tag: str = "still") -> dict[str, Any]:
        """Full-resolution capture, saved with full provenance.

        Two steps on two threads: the owner takes the frame, this thread writes
        it. `capture_all` uses the halves separately so both heads are asked
        before either is written -- the old version completed each camera's
        disk write before requesting the next, which put storage latency inside
        the pair skew.
        """
        return self.save_frame(self.grab_still(raw=raw), tag)

    def capture_preview(self, tag: str = "view") -> dict[str, Any]:
        """Save the preview frame exactly as displayed -- post-pipeline.

        Distinct from capture_still on purpose. This is low-resolution, gamma
        shaped, possibly with a grid drawn on it: a record of *what you were
        looking at*, useful for lab notes and for documenting an alignment
        state. It is not measurement data. Never fit anything to these.

        That last sentence is now enforced rather than written down: the frame
        is stamped `diagnostic` on its way out, so it is named
        `diagnostic_view_...` on disk and both offline readers refuse it. It
        used to rely on the reader noticing `space` and the pipeline block,
        which is the same shape of mistake as trusting a buffer because it has
        plausible structure -- correct information, in a place nobody checks.
        """
        frame = self.latest()
        if frame is None:
            raise RuntimeError(f"{self.cam_id}: no preview frame yet")
        return self.save_frame(replace(frame, validity=DIAGNOSTIC), tag)

    def set_controls(self, controls: dict[str, Any]) -> None:
        """Sensor controls, applied by the owner thread.

        Controls reach the SDK, so they go through the queue like everything
        else. They apply to FUTURE requests: a control submitted while a
        request is already in hand cannot have affected it, and the effective
        values for any given frame come from that frame's own metadata.
        """
        self.owner.submit(
            "control", lambda: self.source.set_controls(controls),
            CONTROL_DEADLINE_S,
        )

    def request_frame_rate(self, fps: float | None) -> float | None:
        """Ask this head's sensor for a frame rate. None restores the config.

        Through the command queue like any other camera access, and the result
        is returned rather than fired and forgotten: the recording refuses to
        arm if a rate it asked for was not applied, so the answer is the point.
        """
        cmd = self.owner.submit(
            "control", lambda: self.source.request_frame_rate(fps),
            CONTROL_DEADLINE_S,
        )
        return cmd.result

    def control_spec(self) -> dict[str, dict[str, Any]]:
        """Advertised control ranges, snapshotted at open.

        Served from the snapshot rather than the camera: it is a property of
        the configuration, the UI asks for it on every page load, and a
        round-trip through the command queue for a constant would be latency
        bought for nothing.
        """
        return self._control_spec

    def grab_full(self, timeout: float = 3.0) -> Frame | None:
        """A full-resolution mono frame, served by the capture thread.

        The caller never touches the camera. It raises a flag, the capture loop
        pulls `main` out of the request it is already holding, and the frame
        comes back here -- same exposure as the preview it arrived with. See
        cameras/base.py for why a second consumer is not allowed to exist.

        Returns None if no frame arrives in `timeout`, which is what a stalled
        camera looks like from here and is the caller's cue to say so rather
        than to retry.
        """
        return self.source.wait_full_frame(timeout)

    def presence_stage(self):
        """The checkerboard-presence stage, if this camera has one."""
        for st in self.pipeline.describe():
            if st["type"] == "checkerboard_presence":
                return self.pipeline.stage(st["name"])
        return None

    def bind_pipeline(self) -> None:
        """Wire stages that need to read another stage's parameters.

        Only one such link exists: the presence map counts saddle peaks into
        the MLA's micro-images, so it must read the same geometry the crops use
        rather than keeping a second copy that can drift. Re-run whenever the
        pipeline changes -- a stage added at runtime has no idea what else is
        in the pipeline with it.
        """
        presence, mla = self.presence_stage(), self.mla_stage()
        if presence is not None:
            presence.bind_geometry(mla)

    def mla_stage(self):
        """The MLA overlay stage, if this camera has one. None otherwise.

        The web layer needs it to derive sub-aperture crops from the same
        parameters the overlay draws with -- one source of truth, so the boxes
        you see and the crops you get cannot drift apart.
        """
        for st in self.pipeline.describe():
            if st["type"] == "mla_grid_overlay":
                return self.pipeline.stage(st["name"])
        return None

    def status(self) -> dict[str, Any]:
        version, frame = self.preview.get()
        return {
            "cam_id": self.cam_id,
            "label": self.label,
            "backend": self.cfg.backend,
            "open": self.source.is_open,
            # Four rate numbers, and the distinction between them is the whole
            # point. `fps` and `sensor_fps` are MEASURED and fall to zero when
            # the thing they measure stops; `process_fps` and `configured_fps`
            # are what was asked for and never change on their own. Reporting
            # the configured sensor rate under the name `sensor_fps`, which is
            # what this did before, answered the second question in the shape
            # of an answer to the first.
            "fps": round(self.rate.fps, 2),                 # pipeline, measured
            "sensor_fps": round(self.acquired.fps, 2),      # acquisition, measured
            "process_fps": (round(1.0 / self.process_interval, 2)
                            if self.process_interval > 0 else None),
            "configured_fps": float(self.cfg.fps),
            "skipped": self.skipped,
            "frames": version,
            # Seconds since the last acquisition and the last publish. These
            # are what a viewer needs to decide whether an image on screen is
            # current: a frame count that has stopped rising is only visible to
            # something that remembers the previous count.
            "acquired_age_s": _round_or_none(self.acquired.age),
            "published_age_s": _round_or_none(self.rate.age),
            "errors": self.errors,
            "last_error": self.last_error,
            # Stage failures, which the capture-loop error count never saw:
            # the pipeline catches them and passes the frame through.
            "stage_failures": self.pipeline.failures,
            "lifecycle": self.lifecycle,
            # Non-empty when the saved state was written for a different
            # sensor. In status rather than only in a start-up log line,
            # because an operator who restarts after a module swap needs to
            # know their alignment did not carry over at the moment they are
            # wondering why the grid is wrong.
            "sensor_changed": list(self.sensor_changed),
            "alignment": self.alignment_record(),
            # The command queue. `max_depth` and `max_age_s` are the two a
            # bench run reads: if neither ever approached its bound, the
            # capacity is not what is limiting anything.
            "commands": self.owner.state(),
            # Per-head recording counters, from the CAPTURE side. The recorder
            # reports its own; these are what the loop saw, and the two must
            # agree -- a divergence means a frame went missing between the
            # capture thread and the recorder, which is the one loss neither
            # side can see alone.
            "recorded": self.recorded,
            "record_dropped": self.record_dropped,
            "preview_shape": list(frame.shape) if frame is not None else None,
            "live": self.live_controls(),
            "info": self.source.describe().as_dict() if self.source.is_open else None,
        }

    def latest(self) -> Frame | None:
        return self.preview.get()[1]

    # -- live sensor readback --------------------------------------------

    def live_controls(self) -> dict[str, Any]:
        """What the sensor is *actually* doing right now, from frame metadata.

        Distinct from what was requested. Under auto-exposure the two differ by
        definition, and the whole point of showing this is that the AE-chosen
        exposure is a number you want to read off and then pin.
        """
        frame = self.latest()
        if frame is None:
            return {}
        out: dict[str, Any] = {}
        for key in ("ExposureTime", "AnalogueGain", "DigitalGain", "AeLocked"):
            if key in frame.meta:
                v = frame.meta[key]
                out[key] = round(float(v), 4) if isinstance(v, (int, float)) else v
        out["AeEnable"] = bool(self.source.auto_exposure)
        return out

    # -- state -----------------------------------------------------------

    def state_snapshot(self) -> dict[str, Any]:
        return {
            "pipeline": self.pipeline.settings_snapshot(),
            "controls": self.source.requested_controls(),
            # Orientation belongs here as much as the controls do. It describes
            # how the camera is bolted down, which does not change when the
            # process restarts -- and leaving it out is worse than merely
            # forgetting a setting: the saved pipeline carries the MLA
            # alignment's `reference_rotate_deg`, so a restart would find a
            # portrait-referenced grid on a camera the config says is
            # landscape, rebase it back, and undo the turn silently.
            "orientation": self.source.orientation,
            # Which sensor this state belongs to. Saved so that restoring it
            # onto a DIFFERENT module can be noticed: the state file is keyed
            # on the logical head name ("left"), so a replacement module in the
            # same socket under the same name would otherwise inherit the old
            # one's exposure, its MLA alignment and its reference geometry
            # without a word. That is S8 in the portability review, and the
            # pipeline block is the part that matters -- the alignment is in
            # sensor pixels and is not transferable.
            "sensor_identity": self.sensor_identity(),
            # Saved so the gate survives a restart: the alignment is exactly as
            # unverified afterwards as before.
            "alignment_unverified": list(self.alignment_unverified),
            "alignment_flagged_t": self.alignment_flagged_t,
        }

    def sensor_identity(self) -> dict[str, Any]:
        """What would have to match for saved sensor-specific state to apply.

        Model, the negotiated raw format, the frame geometry and the sample
        depth. **Not a serial number** -- CSI modules do not generally expose
        one, which is a limit worth stating rather than papering over: two
        identical modules swapped between sockets are indistinguishable here.
        This catches a change of TYPE, not a change of unit.
        """
        try:
            info = self.source.describe()
        except Exception:                                 # noqa: BLE001
            return {}
        try:
            caps = self.source.raw_capabilities() or {}
        except Exception:                                 # noqa: BLE001
            caps = {}
        return {
            "model": str(info.model),
            "backend": str(info.backend),
            # SORTED, so a quarter turn is not mistaken for a different
            # sensor. `full_resolution` is post-orientation, and comparing it
            # directly made restoring a saved 90-degree rotation look like a
            # module swap -- which the suite caught immediately, and which is
            # the right kind of false positive to find in a test rather than
            # on a bench. A replacement whose two dimensions are the old
            # ones transposed goes undetected here; that is the same pixel
            # array and the alignment does transfer.
            "frame_shape": sorted(int(v) for v in info.full_resolution),
            "full_resolution": list(info.full_resolution),
            "mono": bool(info.mono),
            "raw_format": str(caps.get("negotiated") or ""),
            "sample_bits": caps.get("delivered_bits"),
            "pixel_pitch_mm": info.pixel_pitch_mm,
        }

    # Which parts of a saved snapshot are specific to the sensor that produced
    # them. The MLA alignment is expressed in that sensor's pixels; the
    # controls are in that sensor's own units and ranges. Orientation is NOT
    # here: it describes how the camera is bolted down, which a module swap in
    # the same mount does not change.
    SENSOR_SPECIFIC_STATE = ("pipeline", "controls")

    def apply_state(self, state: dict[str, Any]) -> list[str]:
        """Restore a saved snapshot. Returns human-readable notes about
        anything that could not be applied, rather than raising -- a state file
        written before a config change must not stop the rig from starting."""
        notes: list[str] = []

        # Does this state belong to the sensor that is actually here?
        #
        # Saved state is keyed on the logical head name, so a replaced module
        # in the same socket is handed the old one's state. The orientation
        # still applies -- the mount has not moved -- but the MLA alignment is
        # in the old sensor's pixels and the controls are in its units, and
        # applying either silently is how a calibration of one sensor comes to
        # look like a calibration of another.
        saved_identity = state.get("sensor_identity") or {}
        differences = _identity_differences(saved_identity,
                                            self.sensor_identity())
        if differences:
            self.sensor_changed = list(differences)
            self.alignment_flagged_t = time.time()
            self.alignment_unverified = [
                "the sensor changed since this alignment was saved ("
                + "; ".join(differences) + "), so the saved MLA alignment was "
                "not restored and the grid is unverified"]
            self.alignment_confirmed_t = None
            notes.append(
                f"{self.cam_id}: the saved state was written for a different "
                f"sensor ({'; '.join(differences)}). Orientation HAS been "
                f"restored; the MLA alignment and the sensor controls have NOT, "
                f"because they are expressed in the old sensor's pixels and "
                f"units. Re-align the grid and re-run the calibration. Nothing "
                f"has been deleted -- the saved values are still in the state "
                f"file.")
            state = {k: v for k, v in state.items()
                     if k not in self.SENSOR_SPECIFIC_STATE}

        # A gate saved by an earlier run stands until the operator confirms. It
        # is restored whether or not THIS start found a sensor change: the
        # change was found the first time, and the alignment has not been
        # verified since.
        saved_flag = state.get("alignment_unverified") or []
        if saved_flag and not self.alignment_unverified:
            self.alignment_unverified = [str(r) for r in saved_flag]
            self.alignment_flagged_t = state.get("alignment_flagged_t")

        # Orientation before the pipeline, for reading rather than for
        # correctness: what actually matters is that both are in place before
        # bind_sensor runs, and Application._restore_state calls that
        # afterwards. What is NOT optional is that orientation is restored at
        # all -- the saved pipeline carries the alignment's
        # `reference_rotate_deg`, so without it a restart finds a
        # portrait-referenced grid on a camera the config calls landscape,
        # rebases it back, and undoes the turn with a warning that reads like
        # the 728->1456 migration it is not.
        orientation = state.get("orientation") or {}
        if orientation:
            try:
                deg = int(orientation.get("rotate_deg", self.cfg.rotate_deg) or 0)
                if deg in (0, 90, 180, 270):
                    self.cfg.rotate_deg = deg
                else:
                    notes.append(f"{self.cam_id}: saved rotate_deg {deg} is not a "
                                 f"quarter turn, ignored")
                for key in ("flip_horizontal", "flip_vertical"):
                    if key in orientation:
                        setattr(self.cfg, key, bool(orientation[key]))
            except (TypeError, ValueError) as exc:
                notes.append(f"{self.cam_id}: orientation not restored ({exc})")

        for stage_name, values in (state.get("pipeline") or {}).items():
            values = {k: v for k, v in values.items() if k != "type"}
            try:
                self.pipeline.update_params(stage_name, values)
            except KeyError:
                notes.append(f"{self.cam_id}: no stage {stage_name!r} any more, skipped")
            except Exception as exc:
                notes.append(f"{self.cam_id}/{stage_name}: {exc}")
        controls = state.get("controls") or {}
        if controls:
            try:
                self.set_controls(controls)
            except Exception as exc:
                notes.append(f"{self.cam_id}: controls not restored ({exc})")
        return notes


class Application:
    def __init__(
        self,
        cfg: AppConfig,
        state_path: Path | str | None = None,
        restore: bool = True,
    ) -> None:
        self.cfg = cfg
        self.writer = SessionWriter(cfg.storage, cfg.storage_root)
        # Stage 5. One manager for the whole rig, not one per camera: a
        # recording spans the heads, and two managers would each apply a
        # conservative memory limit whose sum is not conservative.
        self.recording = RecordingManager(cfg.storage, self.writer)
        self.cameras: dict[str, CameraRuntime] = {
            c.cam_id: CameraRuntime(c, self.writer, process_fps=cfg.server.preview_fps)
            for c in cfg.cameras
        }
        for cam in self.cameras.values():
            cam.recorder = self.recording
        # The recorder asks for a frame rate through this rather than holding
        # the runtimes: every camera access belongs to that head's owner
        # thread, and the manager is called from the web thread.
        self.recording.rate_setter = self._request_frame_rate
        # What a recording needs to say about the optics, supplied here for the
        # same reason: the manager runs on the web thread and must not reach
        # into a camera. These read configuration and stage parameters only.
        self.recording.snapshot_provider = self._geometry_snapshot
        self.recording.orientation_provider = self._recorder_geometry
        self.recording.alignment_gate = self.alignment_blockers
        self.started_at = time.time()
        # Declared before a session, frozen once one starts. Persisted with
        # everything else so the board and acceptance settings survive a
        # restart mid-way through a calibration afternoon.
        self.calibration = CalibrationSettings()
        # The open calibration session, if any. Owned here rather than by the
        # web layer so it survives a browser reload: the operator has both
        # hands on the board and cannot be expected to notice a dropped tab.
        self.session: Any = None
        self.session_settings: CalibrationSettings | None = None
        # What the server was told to listen on. Set by __main__ before uvicorn
        # starts; the default is what an embedded or test Application reports.
        self.bound: tuple[str, int] = (cfg.server.host, cfg.server.port)
        self.restore = restore
        self.state = StateStore(Path(state_path), self._state_snapshot) if state_path else None
        self.restore_notes: list[str] = []
        self._storage_stop = threading.Event()
        self._storage_thread: threading.Thread | None = None

    # -- state -----------------------------------------------------------

    def _state_snapshot(self) -> dict[str, Any]:
        return {
            "config": str(getattr(self.cfg, "source_path", "") or ""),
            "cameras": {cid: cam.state_snapshot() for cid, cam in self.cameras.items()},
            "calibration": self.calibration.model_dump(),
        }

    # -- what recordings say about the optics -----------------------------

    def _geometry_snapshot(self, cam_id: str) -> dict[str, Any]:
        return self.cameras[cam_id].geometry_snapshot()

    def _recorder_geometry(self, cam_id: str) -> dict[str, Any] | None:
        cam = self.cameras.get(cam_id)
        if cam is None or not cam.source.is_open:
            return None
        return cam.recorder_geometry()

    def alignment_blockers(self, heads: tuple[str, ...]) -> list[str]:
        """Reasons a calibration recording must not be made on these heads."""
        out: list[str] = []
        for cam_id in heads:
            cam = self.cameras.get(cam_id)
            if cam is not None and cam.alignment_unverified:
                out.append(f"{cam_id}: " + "; ".join(cam.alignment_unverified))
        return out

    # -- calibration ------------------------------------------------------

    def calibration_readiness(self) -> dict[str, Any]:
        return readiness_report(list(self.cameras.values()), self.calibration)

    def calibration_derived(self) -> dict[str, Any]:
        """Nominal optics -> the numbers that decide whether the board is right.

        Uses the first camera's grid pitch, since the two heads share a design
        and the figure is an aid to choosing a target, not a measurement.
        """
        pitch = 100.0
        pitch_mm: float | None = None
        pitch_source = "unknown"
        for cam in self.cameras.values():
            stage = cam.mla_stage()
            if stage is not None:
                pitch = float(stage.params.pitch_px)
                pitch_mm, pitch_source = camera_pitch(cam)
                break
        if pitch_mm is None:
            # No camera, or a camera that cannot say. Rather than silently
            # using one sensor's pitch -- which is what the module constant
            # did -- the result comes back marked unavailable and the UI shows
            # that instead of plausible millimetres. See
            # calibration/settings.DerivedOptics.compute.
            return DerivedOptics.compute(
                self.calibration.optics, self.calibration.board, pitch,
                pitch_mm=None, pitch_source=pitch_source,
            ).model_dump()
        return DerivedOptics.compute(
            self.calibration.optics, self.calibration.board, pitch,
            pitch_mm=pitch_mm, pitch_source=pitch_source,
        ).model_dump()

    # -- the calibration session -------------------------------------------
    #
    # One session at a time, owned here so it survives a browser reload and so
    # the console is a view of it rather than the thing that holds it.
    #
    # What runs while a session is open: the presence map, which is a pipeline
    # stage on preview frames the cameras already produce, and a decision loop
    # that reads it. Nothing else. Full-resolution frames are pulled through
    # the capture thread once per pose. See calibration/session.py.

    @property
    def session_running(self) -> bool:
        return bool(self.session and self.session.running)

    def session_start(self) -> dict[str, Any]:
        """Open a capture session. Raises on a blocked precondition."""
        readiness = self.calibration_readiness()
        if not readiness["ready"]:
            raise RuntimeError("; ".join(readiness["blocking_failures"]))
        self.session_stop()
        from .calibration.session import CaptureSession  # noqa: PLC0415 - needs cv2

        # Settings are frozen for the life of the session. Changing the board
        # halfway through would make the poses already recorded describe a
        # different object, and nothing in the files would say so.
        self.session_settings = self.calibration.model_copy(deep=True)
        self.session = CaptureSession(
            self.cameras,
            self.session_settings,
            root=self.writer.session_dir,
            storage_free_bytes=lambda: self.writer.state()["free_bytes"],
        )
        self.session.start()
        return self.session_state()

    def session_stop(self) -> dict[str, Any]:
        if self.session is not None:
            self.session.stop()
        return self.session_state()

    def session_state(self) -> dict[str, Any]:
        if self.session is None:
            return {
                "running": False, "phase": "idle", "title": "READY",
                "hint": "press start", "poses": 0, "recorded": 0,
                "events": [], "cameras": {}, "depth_px": [],
            }
        return self.session.state()

    def session_force(self) -> dict[str, Any]:
        if self.session is not None:
            self.session.force()
        return self.session_state()

    def session_discard(self) -> dict[str, Any]:
        if self.session is not None:
            self.session.discard_last()
        return self.session_state()

    def presence_overlay(self, cam_id: str):
        """The current preview with every saddle peak and tile count drawn.

        The answer to "no board is being noticed". A number cannot distinguish
        a misplaced grid from a board whose squares are too large from a lens
        cap; a picture with the peaks marked and the counts written in each
        micro-image does it at a glance.
        """
        from .calibration.presence import peaks_overlay  # noqa: PLC0415 - needs cv2

        cam = self.camera(cam_id)
        stage, mla = cam.presence_stage(), cam.mla_stage()
        frame = cam.latest()
        if stage is None or mla is None or frame is None or stage._detector is None:
            return None
        h, w = frame.data.shape[:2]
        return peaks_overlay(
            frame.data, stage._detector, mla.geometry_for(w, h),
            float(mla.params.crop_scale), int(stage.params.min_corners),
        )

    def session_shot(self, cam_id: str):
        """The annotated review image for the last pose, or None."""
        if self.session is None:
            return None
        return self.session.last_shot.get(cam_id)

    # -- storage -----------------------------------------------------------

    def storage_state(self) -> dict[str, Any]:
        """Devices on offer, and where output is currently going."""
        from .storage.devices import DATA_SUBDIR, list_devices  # noqa: PLC0415

        state = self.writer.state()
        active_mount = state["mount"]
        return {
            "active": state,
            "subdir": DATA_SUBDIR,
            "devices": [
                {**d.as_dict(), "active": d.mount == active_mount}
                for d in list_devices([self.cfg.storage_root])
            ],
        }

    def _storage_watch(self) -> None:
        """Notice a pulled disk within a couple of seconds, not at the next
        capture. Polling, because there is no portable mount-change signal and
        inotify does not fire on /proc/mounts the way you would hope."""
        while not self._storage_stop.wait(2.0):
            try:
                self.writer.check_and_recover()
            except Exception:
                log.exception("storage watch failed")
            try:
                # The recorder's ceilings live here too -- the drop ceiling
                # needs a denominator, the free-space reserve is a statvfs
                # call, and finishing a recording means closing chunk files and
                # writing a journal. None of those belongs in a frame callback.
                self.recording.watch()
            except Exception:
                log.exception("recording watch failed")

    def mark_dirty(self) -> None:
        """Call after any parameter or control change so autosave picks it up."""
        if self.state:
            self.state.mark_dirty()

    def _restore_state(self) -> None:
        if not (self.state and self.restore):
            return
        data = self.state.load()
        if "calibration" in data:
            try:
                self.calibration = CalibrationSettings.model_validate(data["calibration"])
            except Exception as exc:
                self.restore_notes.append(f"calibration settings not restored ({exc})")
        for cam_id, cam_state in (data.get("cameras") or {}).items():
            cam = self.cameras.get(cam_id)
            if cam is None:
                self.restore_notes.append(f"saved state names camera {cam_id!r}, not in config")
                continue
            self.restore_notes.extend(cam.apply_state(cam_state))
        for note in self.restore_notes:
            log.warning("restore: %s", note)

    def start(self) -> None:
        failures: list[str] = []
        for cam in self.cameras.values():
            try:
                cam.start()
            except Exception as exc:
                # One dead camera must not prevent the other from running --
                # half a rig is still useful for alignment work.
                failures.append(f"{cam.cam_id}: {exc}")
                log.exception("%s: failed to start", cam.cam_id)
        if failures and len(failures) == len(self.cameras):
            raise RuntimeError("no cameras started:\n  " + "\n  ".join(failures))
        # Restore only after the cameras are open: sensor controls need a live
        # device, and a pipeline parameter is meaningless before its stage
        # exists.
        self._restore_state()
        # ...and re-bind the MLA units afterwards, because a state file written
        # before the parameters were sensor-native carries its own
        # reference_width and has just overwritten what cam.start() bound. The
        # rebase is idempotent, so doing it twice costs nothing and skipping it
        # here would silently restore a preview-referenced grid over a
        # sensor-referenced one -- a factor of two, from a file, after
        # everything upstream was made correct.
        for cam in self.cameras.values():
            mla = cam.mla_stage()
            if mla is not None and cam.source.is_open:
                w, h = cam.source.describe().full_resolution
                mla.bind_sensor(int(w), int(h), Orientation.of(cam.cfg))
        # The orientation each camera registered with the recorder was read when
        # it OPENED, before the saved state was restored. Say it again now that
        # it is final, or every journal carries the open-time value.
        for cam in self.cameras.values():
            cam.refresh_recorder_geometry()
        if self.state:
            self.state.start_autosave()

        self._storage_stop.clear()
        self._storage_thread = threading.Thread(
            target=self._storage_watch, name="storage-watch", daemon=True
        )
        self._storage_thread.start()

        self.writer.write_session_manifest(
            {
                # This file is the configuration at START-UP and nothing else.
                # In the 22 October pilot it said MLA disabled, 30 fps, 8 ms and
                # gain 1.0 for recordings that ran at 20 fps, 16 ms and gain
                # ~4.95. Per-recording and per-still settings are in each
                # recording.json and each sidecar; this is not a source for any
                # of them.
                "snapshot": "initial state at start-up",
                "valid_for_recording_settings": False,
                "see_instead": ("recording.json (per recording) and the .json "
                                "sidecar beside each still"),
                "started": self.started_at,
                "restore_notes": self.restore_notes,
                "config": self.cfg.model_dump(),
                "cameras": {cid: c.status() for cid, c in self.cameras.items()},
                "start_failures": failures,
            }
        )

    def stop(self) -> None:
        # The recording first, and before the storage watch: a continuous
        # recording holds open chunk files and a storage admission, and
        # stopping the cameras underneath it would leave both. An unsaved
        # BURST is deliberately not flushed here -- writing gigabytes during a
        # shutdown that systemd gives fifteen seconds for would be a worse
        # failure than losing it, and the state machine already says in plain
        # words that RAM does not survive a restart.
        try:
            if self.recording.active == "continuous":
                self.recording.stop_continuous()
        except Exception:
            log.exception("error stopping the recording")
        if self.recording.burst.unsaved:
            log.error(
                "shutting down with an UNSAVED burst in RAM (%s). It is being "
                "lost: RAM does not survive a process restart, and flushing "
                "gigabytes inside a shutdown budget is not safe either.",
                {c: b.count for c, b in self.recording.burst.buffers.items()})
        # The session next: its loop pulls frames from the cameras, so
        # stopping it after the sources close would raise on the way out.
        self.session_stop()
        self._storage_stop.set()
        if self._storage_thread:
            self._storage_thread.join(timeout=3.0)
            self._storage_thread = None
        # Save before closing the cameras: a snapshot taken after teardown
        # would read controls off a closed device.
        if self.state:
            self.state.stop(final_save=True)
        for cam in self.cameras.values():
            try:
                cam.stop()
            except Exception:
                log.exception("%s: error stopping", cam.cam_id)

    def camera(self, cam_id: str) -> CameraRuntime:
        try:
            return self.cameras[cam_id]
        except KeyError:
            raise KeyError(f"no camera {cam_id!r}; have {sorted(self.cameras)}") from None

    def _request_frame_rate(self, cam_id: str,
                            fps: float | None) -> float | None:
        """Ask one head for a frame rate. `None` back means it cannot.

        A head that is not running also answers `None`: it has no owner thread
        to apply anything, and a recording must not be armed believing a rate
        was set on a camera that is stopped.
        """
        cam = self.cameras.get(cam_id)
        if cam is None or cam.lifecycle != "running":
            return None
        return cam.request_frame_rate(fps)

    def status(self) -> dict[str, Any]:
        # `network` is here so a rig whose DHCP lease moved can be asked where
        # it went -- curl http://<whatever-still-works>/api/status | jq .network
        # -- rather than scanned for. Recomputed per call, cheaply, because an
        # address obtained at start-up is exactly the one that goes stale.
        host, port = self.bound
        return {
            "uptime_s": round(time.time() - self.started_at, 1),
            "session_dir": str(self.writer.session_dir),
            "storage": self.writer.state(),
            "health": host_health(),
            "network": net.describe(port, host),
            "session_running": self.session_running,
            "state_file": str(self.state.path) if self.state else None,
            "recording": self.recording.status(),
            "cameras": [c.status() for c in self.cameras.values()],
        }
