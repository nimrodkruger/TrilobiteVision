"""One object the application and the web layer talk to about recording.

Both recorders, the pre-flight and the plan selection behind a single surface,
because the capture loop needs exactly one question answered per frame -- "do
you want this?" -- and asking two recorders separately in the hot path is how
the two end up both wanting it.

**Only one recorder may be active at a time**, and that is a rule rather than
an implementation convenience: a burst and a continuous recording would
compete for the same memory, the same disk bandwidth and the same frames, and
the sum of two conservative memory limits is not a conservative memory limit.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import numpy as np

from ..config import StorageConfig
from ..storage.writer import SessionWriter
from . import burst as burst_mod
from . import continuous as cont_mod
from . import ladder
from . import preflight as preflight_mod
from .buffer import FrameMeta
from .ladder import Plan, enumerate_plans

log = logging.getLogger(__name__)

BURST = "burst"
CONTINUOUS = "continuous"

# How long Start waits for every head's capture loop to reach the recording
# branch. One frame period at 30 fps is 33 ms, so this is ~150 of them: ample
# for a working head and short enough that a dead one is reported promptly.
START_WAIT_S = 5.0


def _missing_heads(missing: tuple[str, ...], wait_s: float) -> str:
    return (
        f"{', '.join(missing)} delivered no frame within {wait_s:.0f} s, so "
        f"the recording was stopped before it began. A recording that "
        f"silently contains some of the heads looks complete and is not; "
        f"check that head's status.")


def meta_from_frame(frame: Any) -> FrameMeta:
    """Build the index record for one acquired frame.

    `SensorTimestamp` is taken from the frame's own metadata and **not
    substituted** when absent. It is the only clock with a defined relation to
    exposure, so a None here is a real statement about what the driver
    delivered, and filling it with `t_mono` would produce an index that looks
    usable for timing and is not.
    """
    meta = frame.meta or {}
    stamp = meta.get("SensorTimestamp")
    reservations = tuple(meta.get("raw_reservations") or ())
    observed = meta.get("raw_observed_max")

    def number(key: str, cast: Any) -> Any:
        # Effective controls come from the frame's own metadata and are NOT
        # backfilled from the request. bool is excluded because it is an int.
        v = meta.get(key)
        return cast(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    levels = meta.get("SensorBlackLevels")
    try:
        black = tuple(int(v) for v in levels) if levels is not None else None
    except (TypeError, ValueError):
        black = None
    return FrameMeta(
        seq=int(frame.seq),
        t_mono=float(frame.t_mono),
        t_wall=float(frame.t_wall),
        sensor_timestamp=int(stamp) if isinstance(stamp, (int, float)) else None,
        validity=str(frame.validity),
        reservations=reservations,
        observed_max=int(observed) if isinstance(observed, (int, float)) else None,
        exposure_time=number("ExposureTime", int),
        analogue_gain=number("AnalogueGain", float),
        digital_gain=number("DigitalGain", float),
        black_levels=black,
    )


class RecordingManager:
    """Arming, starting, stopping and reporting, for both recorders."""

    def __init__(self, cfg: StorageConfig, writer: SessionWriter) -> None:
        self.cfg = cfg
        self.writer = writer
        self.burst = burst_mod.BurstRecorder(cfg, writer)
        self.continuous = cont_mod.ContinuousRecorder(cfg, writer)
        self.preflight = preflight_mod.Preflight()
        self._lock = threading.RLock()
        # Snapshotted at camera open, on the owner thread: cam_id -> that
        # camera's raw_capabilities(). The pre-flight needs it and must not
        # reach into a camera from the web thread to get it.
        self.camera_caps: dict[str, Any] = {}
        self.geometry: dict[str, Any] = {}
        self.active: str | None = None
        self.last_error: str | None = None
        # The start barrier. See `_begin`.
        # Storage reduction, locked to the first frame of each recording.
        self._store_dtype: str | None = None
        # Per head: cam_id -> the shift locked from that head's first frame.
        self._store_shift: dict[str, int] = {}
        self._store_shift_meta: dict[str, dict[str, Any]] = {}
        # Set by the Application: (cam_id, fps|None) -> achieved fps or None.
        # None from the setter means "this backend cannot change its rate",
        # which is a refusal rather than something to work around.
        self.rate_setter: Any = None
        self._rate_applied: dict[str, Any] = {}
        # Set by the Application, all optional, all called from the web thread
        # and so all required to be safe there (no camera access):
        #   snapshot_provider(cam_id)    -> that head's geometry snapshot
        #   orientation_provider(cam_id) -> {orientation, width, height, oriented}
        #   alignment_gate(heads)        -> reasons the optics cannot be trusted
        self.snapshot_provider: Any = None
        self.orientation_provider: Any = None
        self.alignment_gate: Any = None

        self._entered: set[str] = set()
        self._loops: set[str] = set()
        self._entered_cv = threading.Condition()
        self._awaiting_entry = False

    # -- registration ----------------------------------------------------

    def register(self, cam_id: str, caps: dict[str, Any],
                 width: int, height: int, fps: float,
                 orientation: dict[str, Any] | None = None,
                 oriented: bool = False,
                 sample_bits: int | None = None,
                 alignment: str = "lsb",
                 mono: bool = True) -> None:
        """Called by a camera runtime as it opens. Off the hot path.

        The geometry recorded here must be **the frame this backend's
        `read_raw` will actually deliver**, which is the sensor frame for
        picamera2 (it does not orient; see cameras/base.RawRead) and the
        post-rotation frame for the offline backends (they go through
        `capture_full`, which does). `oriented` says which, and the two have to
        be set together: a plan built for the sensor frame against a backend
        that delivers a turned one is a shape mismatch on every frame.

        `sample_bits`, `alignment` and `mono` are recorded for the same reason
        and were missing until 11 October. Two heads of the same SIZE can still
        differ in what their samples mean -- one 10-bit lsb-aligned, the other
        12-bit left-shifted -- and the recorder shared a single plan, a single
        storage dtype and, worse, a single reduction shift locked from
        whichever head delivered first. The frames would all be the right
        shape, half of them scaled wrongly, and nothing would say so. See
        `common_geometry` and `_reduce`.
        """
        with self._lock:
            self.camera_caps[cam_id] = caps
            self.geometry[cam_id] = {
                "width": int(width), "height": int(height), "fps": float(fps),
                # Carried on every plan, because the stored pixels are in
                # sensor orientation and the reader has to be told what to
                # apply. See ladder.Plan.orientation.
                "orientation": dict(orientation or {}),
                "oriented": bool(oriented),
                # What the samples MEAN, as against how many there are.
                "sample_bits": (None if sample_bits is None
                                else int(sample_bits)),
                "alignment": str(alignment),
                "mono": bool(mono)}

    def update_geometry(self, cam_id: str, orientation: dict[str, Any],
                        width: int, height: int, oriented: bool) -> bool:
        """Re-state a head's orientation and frame after it has changed.

        `register` is called once, when the camera opens, and the orientation it
        was given is then what every plan carries. But the configured
        orientation is not final at that moment: the saved state is restored
        AFTER the cameras open, and the operator can turn a camera later still.
        The recordings of 22 October carried the open-time 0 degrees while the
        stills, and the configuration, said 90.

        Refused while a recording is armed or running, because the plan and the
        buffers were sized for the frame as it was then.
        """
        with self._lock:
            g = self.geometry.get(cam_id)
            if g is None or self.active is not None or self.burst.unsaved:
                return False
            new = {"orientation": dict(orientation), "width": int(width),
                   "height": int(height), "oriented": bool(oriented)}
            if all(g.get(k) == v for k, v in new.items()):
                return False
            g.update(new)
            return True

    def refresh_geometry(self) -> list[str]:
        """Pull every head's CURRENT orientation. Returns what changed."""
        changed: list[str] = []
        provider = self.orientation_provider
        if provider is None:
            return changed
        for cam_id in list(self.geometry):
            try:
                live = provider(cam_id)
            except Exception:                              # noqa: BLE001
                log.exception("%s: could not read the live orientation", cam_id)
                continue
            if live and self.update_geometry(cam_id, **live):
                changed.append(cam_id)
        return changed

    def unregister(self, cam_id: str) -> None:
        with self._lock:
            self.camera_caps.pop(cam_id, None)
            self.geometry.pop(cam_id, None)

    def heads(self) -> tuple[str, ...]:
        return tuple(sorted(self.geometry))

    def common_geometry(self) -> tuple[int, int, float]:
        """The frame the heads agree on, or a refusal.

        Two heads of different sizes cannot go into one plan: the chunk files
        are per head so it would be *storable*, but the plan's arithmetic, the
        buffer sizing and the predicted drop fraction are all per frame, and a
        single number for two different frames is wrong in a way nobody would
        notice until the recording did not fit.
        """
        if not self.geometry:
            raise RuntimeError("no cameras are open, so there is nothing to record")
        sizes = {(g["width"], g["height"]) for g in self.geometry.values()}
        if len(sizes) > 1:
            raise RuntimeError(
                f"the heads report different sensor frames ({sizes}). A single "
                f"recording plan cannot describe both; record them separately.")
        # Sample interpretation, per head. Equal sizes are not equal frames:
        # the depth sets the value scale and the alignment sets where the
        # sample sits in its word, and a single plan carries one of each.
        depths = {g.get("sample_bits") for g in self.geometry.values()}
        if len(depths) > 1:
            raise RuntimeError(
                f"the heads deliver samples of different depths "
                f"({sorted(str(d) for d in depths)}). One recording plan "
                f"carries one depth and one reduction shift, so half the "
                f"frames would be stored at the wrong scale while every frame "
                f"had the right shape. Record them separately.")
        alignments = {str(g.get("alignment")) for g in self.geometry.values()}
        if len(alignments) > 1:
            raise RuntimeError(
                f"the heads report different sample alignments "
                f"({sorted(alignments)}). The shift that takes a sample to its "
                f"top eight bits differs between them by a factor of 64, and "
                f"one plan carries one shift. Record them separately.")
        monos = {bool(g.get("mono")) for g in self.geometry.values()}
        if len(monos) > 1:
            raise RuntimeError(
                "one head is mono and the other is a colour mosaic. The "
                "stored arrays would be indistinguishable and the mosaic "
                "order is not recoverable afterwards. Record them separately.")

        oriented = {bool(g.get("oriented")) for g in self.geometry.values()}
        if len(oriented) > 1:
            # Mixing backends, one of which turns its frames and one of which
            # does not. The sizes happen to match, so nothing would fail -- and
            # the journal would carry one orientation flag for two different
            # conventions, which the reader would apply to both.
            raise RuntimeError(
                "the heads disagree about whether their frames arrive "
                "oriented, so one journal cannot describe both. Record them "
                "separately.")
        w, h = next(iter(sizes))
        fps = min(g["fps"] for g in self.geometry.values())
        return w, h, fps

    @property
    def oriented(self) -> bool:
        return any(bool(g.get("oriented")) for g in self.geometry.values())

    # -- the hot path ----------------------------------------------------

    def wants(self, cam_id: str) -> bool:
        """Does anything want raw frames from this head right now?

        One boolean read per frame, and deliberately not a lock: it is called
        at sensor rate from the capture thread, and a lock here would serialise
        the two capture loops against each other for no benefit. The worst a
        race can do is offer one frame to a recorder that has just stopped,
        which `offer` refuses.
        """
        return (self.burst.wants(cam_id)
                or self.continuous.wants(cam_id))

    def wants_preview(self, cam_id: str) -> bool:
        """Is a preview frame worth taking out of the same request?

        A preview frame is never worth a recorded frame, so while recording the
        preview is published from the recording request at a much lower rate --
        the rate is the caller's own clock, not this. What this answers is the
        stronger question: whether the preview should run at all.

        It should not, once the recording is losing frames. Past half the
        operator's drop ceiling the pipeline pass and the JPEG encode are
        competing for the cores the write path needs, and spending them on a
        picture while data is being lost has the priority backwards. See
        `ContinuousRecorder.preview_suppressed`.
        """
        head = self.continuous.heads.get(cam_id)
        if head is not None and self.continuous.wants(cam_id):
            return not head.preview_suppressed
        return True

    def offer(self, cam_id: str, pixels: np.ndarray, frame: Any) -> bool | None:
        """Hand one acquired raw frame to whichever recorder is running.

        **Three outcomes, not two**, and the third is the one that matters for
        the accounting:

            True   stored
            False  DROPPED -- the recorder was running and had no room
            None   nobody wanted it, because the recording ended between the
                   capture thread's `wants` check and this call

        `None` is not a drop. The recorder did not count that frame as exposed
        either, so counting it as dropped on the capture side would invent a
        discrepancy between two counts that are supposed to agree -- and that
        agreement is how a frame genuinely lost between the capture thread and
        the recorder would be detected. Collapsing the two into one boolean
        made every recording end with one phantom drop.
        """
        meta = meta_from_frame(frame)
        store = self._reduce(pixels, frame)
        kept: bool | None = None
        if self.burst.wants(cam_id):
            kept = self.burst.offer(cam_id, store, meta)
        elif self.continuous.wants(cam_id):
            kept = self.continuous.offer(cam_id, store, meta)
        if kept is not None and self._awaiting_entry:
            # This head's capture loop has reached the recording branch, so it
            # can no longer release a frame to the preview cap. One plain bool
            # read per frame once the barrier is satisfied; see `_begin`.
            self._note_entry(cam_id)
        return kept

    def _reduce(self, pixels: np.ndarray, frame: Any) -> np.ndarray:
        """Apply the plan's storage reduction, on the capture thread.

        Centralised here rather than in each recorder so there is **one** place
        where delivered pixels become stored pixels, and one place where the
        shift that did it is established.

        The shift is locked to each head's first frame and every later frame
        from that head is checked against it. A recording whose frames do not
        all mean the same thing is the failure this stage is written to
        exclude, and a per-frame shift would be exactly that -- so a frame
        whose alignment disagrees fails the recording rather than being
        quietly re-scaled.

        **Per head, not per recording.** It was one shift for both until
        11 October, locked by whichever head delivered first, which meant two
        heads of different depth or alignment would have had the second one's
        frames shifted by the first one's amount: right shape, wrong scale, no
        complaint. `common_geometry` now refuses that pair outright, so this
        should never diverge in practice -- which is exactly why it is worth
        keeping the check rather than relying on the refusal alone.
        """
        if self._store_dtype is None:
            return pixels
        cam_id = str(getattr(frame, "cam_id", "?"))
        want = ladder.shift_to_eight(frame.meta)
        known = self._store_shift.get(cam_id)
        if known is None:
            self._store_shift[cam_id] = want
            self._store_shift_meta[cam_id] = {
                "bits": (frame.meta or {}).get("raw_bits_nominal"),
                "bits_source": (frame.meta or {}).get("raw_bits_source"),
                "sample_shift": (frame.meta or {}).get("raw_sample_shift"),
                "alignment": (frame.meta or {}).get("raw_alignment"),
            }
        elif want != known:
            raise RuntimeError(
                f"{cam_id}: this frame's sample alignment implies a shift of "
                f"{want} and this head has been storing with {known}. The "
                f"stored values would stop meaning the same thing part way "
                f"through the file.")
        return ladder.reduce_to_store(pixels, self._store_dtype,
                                      self._store_shift[cam_id])

    def _arm_reduction(self, plan: Plan) -> None:
        self._store_shift = {}
        self._store_shift_meta = {}
        self._store_dtype = (plan.store_dtype
                             if plan.fmt.reduction == "shift-to-8" else None)

    def reduction_report(self) -> dict[str, Any]:
        """What the stored samples are, for the journal and both readers.

        `scale_to_counts` is the multiplier that takes a stored value back
        towards sensor counts. It is the only way a reader can relate an 8-bit
        recording to a 16-bit one from the same sensor, and it is approximate
        by construction -- the discarded bits are gone.
        """
        if self._store_dtype is None:
            return {"stored_dtype": "uint16", "reduction": "as-delivered",
                    "shift": 0, "scale_to_counts": 1, "per_head": {}}
        # Per head, and the top-level `shift` is only populated when the heads
        # agree -- which `common_geometry` enforces, so in practice always.
        # Reporting one number for two heads that could differ is the kind of
        # claim this whole pass is about not making.
        shifts = set(self._store_shift.values())
        shift = shifts.pop() if len(shifts) == 1 else None
        return {
            "stored_dtype": self._store_dtype,
            "reduction": "shift-to-8",
            "shift": shift,
            "scale_to_counts": (None if shift is None else 2 ** shift),
            "per_head": {c: {"shift": v, "scale_to_counts": 2 ** v}
                         for c, v in self._store_shift.items()},
            "derived_from": {c: dict(m)
                             for c, m in self._store_shift_meta.items()},
            "note": ("the top 8 bits of each sample; multiply by "
                     "scale_to_counts for approximate sensor counts"),
        }

    # -- the start barrier -----------------------------------------------

    def attach_loop(self, cam_id: str) -> None:
        """A capture loop for this head is now turning.

        The start barrier waits on these and not on `register`: a head can be
        registered with no loop behind it (a unit test driving `offer` by hand,
        or a thread that has died), and waiting on such a head would hang a
        start that is otherwise fine. Waiting on a loop that exists is the
        actual question -- see `_begin`.
        """
        with self._entered_cv:
            self._loops.add(cam_id)

    def detach_loop(self, cam_id: str) -> None:
        with self._entered_cv:
            self._loops.discard(cam_id)

    def _note_entry(self, cam_id: str) -> None:
        with self._entered_cv:
            if cam_id not in self._entered:
                self._entered.add(cam_id)
                self._entered_cv.notify_all()

    def _begin(self, heads: tuple[str, ...], begin: Any, wait_s: float
               ) -> tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]]:
        """Start a recorder and **do not return until every head is in it.**

        Without this, `start()` returning meant only that a flag had been set.
        Each capture loop decides once per frame whether to record or to
        release the frame to the preview cap, and a loop that evaluated that
        check microseconds before the flag flipped releases one more frame
        undecoded. That frame is never offered to the recorder, so **nothing
        counts it**: it is not a drop, it is simply absent, which is the one
        kind of loss this stage is built to make impossible.

        The window is a single frame period and would almost never be noticed,
        which is exactly why it has to be closed here rather than tolerated.
        So the contract becomes the stronger one worth having: when Start
        returns, every head is recording.

        A head that has not delivered a frame within `wait_s` is a failure to
        start, not a recording to continue with -- a recording that silently
        contains one of two heads is worse than no recording, because it looks
        complete. The caller stops it and names the heads that did not arrive.
        """
        with self._entered_cv:
            self._entered.clear()
            # Only heads with a live capture loop. Snapshotted before the
            # recorder starts, so a loop that stops during the wait still
            # counts as missing rather than quietly dropping out of the set.
            expected = set(heads) & set(self._loops)
            self._awaiting_entry = True
        try:
            out = begin()
        except BaseException:
            self._awaiting_entry = False
            raise
        deadline = time.monotonic() + max(0.0, wait_s)
        try:
            with self._entered_cv:
                while not expected.issubset(self._entered):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._entered_cv.wait(remaining)
                missing = tuple(sorted(expected - self._entered))
                confirmed = tuple(sorted(expected & self._entered))
        finally:
            self._awaiting_entry = False
        return out, missing, confirmed

    def watch(self) -> None:
        """Called on the application's storage timer. Enforces the ceilings."""
        self.continuous.watch()
        if (self.continuous.state == cont_mod.STOPPING
                and self.active == CONTINUOUS):
            # The recorder decided to stop itself -- drop ceiling, reserve, a
            # lost volume. Finishing the write is this thread's job, not the
            # capture thread's: closing chunks and writing a journal is disk
            # work and must not happen inside a frame callback.
            try:
                self.continuous.stop(reason=self.continuous.stop_reason
                                     or "stopped")
            except Exception as exc:                      # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("could not finish the recording")
            finally:
                self.active = None

    # -- pre-flight ------------------------------------------------------

    def measure(self, budget_bytes: int = 8 << 30,
                budget_seconds: float = 30.0) -> dict[str, Any]:
        with self._lock:
            if self.active is not None:
                raise RuntimeError(
                    f"a {self.active} recording is active; measuring would "
                    f"compete with it for the disk it is writing to.")
        w, h, fps = self.common_geometry()
        pf = preflight_mod.run(
            self.writer, dict(self.camera_caps), width=w, height=h,
            sensor_fps=fps, budget_bytes=budget_bytes,
            budget_seconds=budget_seconds)
        with self._lock:
            self.preflight = pf
        return pf.as_dict(self.writer)

    def options(self) -> dict[str, Any]:
        """Everything the UI needs to offer a configuration.

        Plans come from the pre-flight when it is current, and from the
        conservative default when it is not -- in which case every predicted
        drop fraction is **unknown rather than zero**, which is the one answer
        this must never give by omission.
        """
        try:
            w, h, fps = self.common_geometry()
        except RuntimeError as exc:
            return {"available": False, "reason": str(exc)}

        pf = self.preflight
        current = pf.valid_for(self.writer) and bool(pf.t_wall)
        sustained = pf.sustained_mb_s if current else None
        keys = (set(pf.formats) if current
                else preflight_mod.available_format_keys(self.camera_caps))
        plans = enumerate_plans(
            heads=self.heads(), width=w, height=h, sensor_fps=fps,
            available_formats=keys, sustained_mb_s=sustained,
            delivered_bits=self.delivered_bits())
        state = self.writer.state()
        return {
            "available": True,
            "heads": list(self.heads()),
            "sensor": {"width": w, "height": h, "fps": fps},
            "preflight": pf.as_dict(self.writer),
            "preflight_current": current,
            "plans": plans,
            "storage": {
                "root": state.get("root"),
                "state": state.get("state"),
                "state_human": state.get("state_human"),
                "removable": state.get("removable"),
                "generation": state.get("generation"),
                "usable_bytes": state.get("usable_bytes"),
                "usable_gb": round(state.get("usable_bytes", 0) / 1e9, 2),
                "reserve_bytes": state.get("reserve_bytes"),
            },
            "defaults": {
                "drop_ceiling": self.cfg.max_drop_fraction,
                "chunk_frames": self.cfg.chunk_frames,
                "write_block_frames": self.cfg.write_block_frames,
                # Always False. The override is per save, and the UI must
                # present it unticked every time -- see burst.py.
                "internal_ok": False,
            },
        }

    def delivered_bits(self) -> int | None:
        """The sample depth both heads agree on, or None if not established.

        `common_geometry` has already refused a disagreement, so by the time
        anything asks this there is one answer or none.
        """
        depths = {g.get("sample_bits") for g in self.geometry.values()}
        depths.discard(None)
        if len(depths) == 1:
            return int(depths.pop())
        return None

    def plan(self, key: str, fps: float,
             duration_s: float | None = None) -> Plan:
        # The orientation registered at camera open is not the one in force
        # now if the state was restored or the operator turned the camera since.
        self.refresh_geometry()
        w, h, sensor_fps = self.common_geometry()
        if fps > sensor_fps * 1.001:
            raise ValueError(
                f"{fps:.1f} fps was asked for and the sensor is configured for "
                f"{sensor_fps:.1f}. A recording cannot run faster than the "
                f"frames arrive.")
        return preflight_mod.plan_from(
            key, fps, self.heads(), w, h, duration_s=duration_s,
            orientation={c: dict(g.get("orientation") or {})
                         for c, g in self.geometry.items()},
            oriented=self.oriented,
            delivered_bits=self.delivered_bits())

    # -- what the recording will say about the optics --------------------

    def arm_context(self, plan: Plan,
                    allow_unverified_alignment: bool = False) -> dict[str, Any]:
        """Snapshot the geometry, orientation and settings the recording will
        be journalled with, and refuse to arm on an alignment nobody verified.

        Captured at ARM, and labelled so: the operator can still touch the grid
        between arm and Start, so `start_continuous` takes a second snapshot and
        records what differed.

        The gate is about the optics, not the plan. After a sensor change the
        saved MLA alignment is deliberately not restored, and the values left in
        the session are a partial re-alignment nobody has checked. A recording
        made on that is a recording whose lenslet geometry is wrong by tens of
        pixels at the edge and says nothing of the kind. `allow_unverified_
        alignment` is the deliberate override, per call and never remembered,
        and when it is used the journal says so.
        """
        blocked: list[str] = []
        if self.alignment_gate is not None:
            blocked = list(self.alignment_gate(tuple(plan.heads)) or [])
        if blocked and not allow_unverified_alignment:
            raise RuntimeError(
                "the MLA alignment has not been verified, so a calibration "
                "recording is refused: " + "; ".join(blocked) + ". Re-align the "
                "grid and confirm it (POST /api/alignment/<head>/confirm), or "
                "arm with allow_unverified_alignment to record anyway -- the "
                "journal will say that you did.")
        heads: dict[str, Any] = {}
        for cam_id in plan.heads:
            snap: dict[str, Any] = {}
            if self.snapshot_provider is not None:
                try:
                    snap = dict(self.snapshot_provider(cam_id) or {})
                except Exception as exc:                   # noqa: BLE001
                    log.exception("%s: geometry snapshot failed", cam_id)
                    snap = {"error": f"{type(exc).__name__}: {exc}"}
            planned = (plan.orientation or {}).get(cam_id) or {}
            configured = snap.get("orientation")
            snap["orientation_in_plan"] = dict(planned)
            snap["plan_orientation_matches_configured"] = (
                None if configured is None else dict(planned) == dict(configured))
            heads[cam_id] = snap
        return {
            "geometry": {
                "captured_at": "arm",
                "t_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "heads": heads,
            },
            "alignment_gate": {
                "blocked": bool(blocked),
                "reasons": blocked,
                "overridden": bool(blocked and allow_unverified_alignment),
            },
            "session_json_is_initial_state_only": True,
        }

    @staticmethod
    def _drift(armed: dict[str, Any], now: dict[str, Any]) -> list[str]:
        """Which parts of a head's snapshot differ between arm and Start."""
        out: list[str] = []
        for key in ("orientation", "mla", "controls_requested"):
            if armed.get(key) != now.get(key):
                out.append(key)
        return out

    def _geometry_at_start(self, recorder: Any) -> None:
        """Second snapshot, at Start, beside the arm-time one."""
        ctx = getattr(recorder, "context", None)
        if not ctx or self.snapshot_provider is None:
            return
        armed = (ctx.get("geometry") or {}).get("heads") or {}
        heads: dict[str, Any] = {}
        changed: dict[str, list[str]] = {}
        for cam_id, was in armed.items():
            try:
                snap = dict(self.snapshot_provider(cam_id) or {})
            except Exception:                              # noqa: BLE001
                continue
            heads[cam_id] = snap
            diff = self._drift(was, snap)
            if diff:
                changed[cam_id] = diff
        ctx["geometry_at_start"] = {
            "captured_at": "start",
            "t_iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "heads": heads,
            "changed_since_arm": changed,
        }

    # -- the rate rung ---------------------------------------------------

    def _apply_rate(self, plan: Plan) -> dict[str, Any]:
        """Ask every head for the plan's frame rate, or refuse the plan.

        This is the rung the plan document puts first, and until 10 October it
        was **not implemented at all**: `Plan.fps` was used for arithmetic, for
        the predicted drop fraction and for the directory name, and nothing
        ever asked a sensor for it. Choosing 15 fps on a 30 fps sensor produced
        a recording at 30 fps whose manifest said 15, whose predicted
        bandwidth was half the real one, and whose `frames_per_head` was wrong
        by a factor of two. A plan that is not applied is worse than a plan
        that is refused.

        So: at the sensor's own rate, nothing is requested, because nothing
        needs to be. Below it, every head must accept the rate. A head that
        cannot -- a backend with no rate control, a driver without
        `FrameDurationLimits`, a stopped camera -- fails the arm, naming
        itself.
        """
        _w, _h, sensor_fps = self.common_geometry()
        heads = self.heads()
        if plan.fps >= sensor_fps * 0.99:
            self._rate_applied = {
                "requested_fps": plan.fps, "sensor_fps": sensor_fps,
                "applied": False,
                "reason": "the plan runs at the sensor's configured rate",
            }
            return dict(self._rate_applied)

        if self.rate_setter is None:
            raise RuntimeError(
                f"{plan.fps:.3g} fps was asked for and the sensor runs at "
                f"{sensor_fps:.3g}, but this application has no way to change "
                f"a sensor's rate. Record at {sensor_fps:.3g} fps instead.")

        applied: dict[str, Any] = {}
        failed: list[str] = []
        for cam_id in heads:
            try:
                got = self.rate_setter(cam_id, plan.fps)
            except Exception as exc:                          # noqa: BLE001
                failed.append(f"{cam_id} ({type(exc).__name__}: {exc})")
                continue
            if got is None:
                failed.append(f"{cam_id} (cannot change its frame rate)")
            else:
                applied[cam_id] = float(got)

        if failed:
            # Put back whatever was accepted before the failure, so a refused
            # arm leaves the rig at the rate it was found at. Recorded first,
            # because `_restore_rate` restores what it is told was applied --
            # and on this path that is the heads that said yes before the one
            # that said no, not the plan.
            self._rate_applied = {"applied": True, "per_head": applied}
            self._restore_rate()
            raise RuntimeError(
                f"{plan.fps:.3g} fps could not be set on: "
                f"{'; '.join(failed)}. Refused rather than recording at "
                f"{sensor_fps:.3g} fps under a manifest that says "
                f"{plan.fps:.3g}.")

        self._rate_applied = {
            "requested_fps": plan.fps, "sensor_fps": sensor_fps,
            "applied": True, "per_head": applied,
            # What was asked of the driver. What the sensor actually delivered
            # is measured during the recording and reported separately, since a
            # frame duration the driver accepts is not a cadence it guarantees.
            "note": "requested frame duration; achieved rate is measured",
        }
        return dict(self._rate_applied)

    def _restore_rate(self) -> None:
        """Put every head back on its configured rate. Never raises.

        Called on every path out of a recording, including the failures: a rig
        left at 2 fps after an aborted arm looks like a dead camera, and the
        operator has no control that obviously undoes it.
        """
        if self.rate_setter is None or not self._rate_applied.get("applied"):
            self._rate_applied = {}
            return
        for cam_id in tuple(self._rate_applied.get("per_head") or ()):
            try:
                self.rate_setter(cam_id, None)
            except Exception:                                 # noqa: BLE001
                log.exception("%s: could not restore the configured frame rate",
                              cam_id)
        self._rate_applied = {}

    def rate_report(self) -> dict[str, Any]:
        return dict(self._rate_applied)

    # -- burst -----------------------------------------------------------

    def arm_burst(self, key: str, fps: float,
                  duration_s: float | None = None,
                  frames: int | None = None,
                  allow_unverified_alignment: bool = False) -> dict[str, Any]:
        with self._lock:
            self._require_free(BURST)
            plan = self.plan(key, fps, duration_s)
            context = self.arm_context(plan, allow_unverified_alignment)
            self._apply_rate(plan)
            try:
                self._arm_reduction(plan)
                out = self.burst.arm(plan, frames=frames, context=context)
            except BaseException:
                self._restore_rate()
                raise
            self.active = BURST
            out["rate"] = self.rate_report()
            return out

    def start_burst(self, wait_s: float = START_WAIT_S) -> dict[str, Any]:
        heads = tuple(sorted(self.burst.buffers))
        out, missing, confirmed = self._begin(heads, self.burst.start, wait_s)
        if missing:
            self.burst.stop(reason=f"no frames from {', '.join(missing)}")
            raise RuntimeError(_missing_heads(missing, wait_s))
        self._geometry_at_start(self.burst)
        out["heads_confirmed"] = list(confirmed)
        return out

    def stop_burst(self) -> dict[str, Any]:
        return self.burst.stop()

    def save_burst(self, internal_ok: bool = False,
                   label: str | None = None) -> dict[str, Any]:
        out = self.burst.flush(internal_ok=internal_ok, label=label,
                               rate=self.rate_report(),
                               reduction=self.reduction_report())
        return out

    def discard_burst(self) -> dict[str, Any]:
        return self.burst.discard()

    def release_burst(self) -> dict[str, Any]:
        out = self.burst.disarm()
        with self._lock:
            if self.active == BURST:
                self.active = None
        # The buffers are gone, so the rate the burst asked for has no owner.
        self._restore_rate()
        return out

    # -- continuous ------------------------------------------------------

    def feasibility(self, key: str, fps: float,
                    duration_s: float | None) -> dict[str, Any]:
        plan = self.plan(key, fps, duration_s)
        sustained = (self.preflight.sustained_mb_s
                     if self.preflight.valid_for(self.writer) else None)
        return self.continuous.feasibility(plan, sustained)

    def arm_continuous(self, key: str, fps: float,
                       duration_s: float | None = None,
                       internal_ok: bool = False,
                       max_drop_fraction: float | None = None,
                       slots: int | None = None,
                       allow_unverified_alignment: bool = False) -> dict[str, Any]:
        with self._lock:
            self._require_free(CONTINUOUS)
            plan = self.plan(key, fps, duration_s)
            context = self.arm_context(plan, allow_unverified_alignment)
            self._apply_rate(plan)
            try:
                self._arm_reduction(plan)
                out = self.continuous.arm(
                    plan, slots=slots, internal_ok=internal_ok,
                    max_drop_fraction=max_drop_fraction, context=context)
            except BaseException:
                self._restore_rate()
                raise
            self.active = CONTINUOUS
            out["rate"] = self.rate_report()
            return out

    def start_continuous(self, wait_s: float = START_WAIT_S) -> dict[str, Any]:
        heads = tuple(sorted(self.continuous.heads))
        out, missing, confirmed = self._begin(
            heads, self.continuous.start, wait_s)
        if missing:
            try:
                self.continuous.stop(reason=f"no frames from {', '.join(missing)}")
            finally:
                with self._lock:
                    self.active = None
            raise RuntimeError(_missing_heads(missing, wait_s))
        self._geometry_at_start(self.continuous)
        # The heads OBSERVED in the recording branch, not the plan's heads.
        # They differ only when a head has no capture loop behind it, which in
        # production does not happen and in a test means the test is driving
        # `offer` by hand -- and reporting the plan here would state as fact
        # something that was never checked.
        out["heads_confirmed"] = list(confirmed)
        return out

    def stop_continuous(self) -> dict[str, Any]:
        out = self.continuous.stop(
            rate=self.rate_report(), reduction=self.reduction_report())
        with self._lock:
            self.active = None
        self._restore_rate()
        return out

    # -- state -----------------------------------------------------------

    def _require_free(self, wanted: str) -> None:
        if self.burst.unsaved:
            raise RuntimeError(
                "there is a burst in RAM that has not been saved. It exists "
                "nowhere else and would be lost. Save it, or discard it "
                "explicitly.")
        if self.active is not None and self.active != wanted:
            raise RuntimeError(
                f"a {self.active} recording is already armed or running. Only "
                f"one recorder runs at a time: two would compete for the same "
                f"memory, the same disk bandwidth and the same frames.")

    def status(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "burst": self.burst.status(),
            "continuous": self.continuous.status(),
            "preflight": self.preflight.as_dict(self.writer),
            "heads": list(self.heads()),
            "last_error": self.last_error,
        }
