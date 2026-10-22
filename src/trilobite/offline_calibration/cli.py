"""Command line: `python -m trilobite.offline_calibration <command>` (= trilobite-calibrate).

No numerical algorithms live here; every command calls the library stages.
Exit statuses: 0 ok, 2 input/config error, 3 interrupted, 4 numerical
failure, 5 validation rejected, 6 awaiting review, 7 awaiting input.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .contracts import (
    EXIT_AWAITING_INPUT,
    EXIT_INPUT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_OK,
    CalibrationError,
)


def _parse_pair(s: str, what: str) -> tuple[int, int]:
    try:
        a, b = s.lower().split("x")
        return int(a), int(b)
    except ValueError:
        raise SystemExit(f"{what} must look like 6x4, got {s!r}") from None


def cmd_inspect(a) -> int:
    from ..recording.reader import RecordingError, open_recording
    from .config import load_dataset

    ds = load_dataset(a.dataset)
    print(
        f"dataset {ds.m.dataset_id}  ({len(ds.m.sessions)} recordings, analysis schema "
        f"{ds.m.schema_version}, development_only={ds.m.analysis.development_only})"
    )
    for s in ds.m.sessions:
        p = ds.resolve(s.path)
        try:
            rec = open_recording(p, coordinate_frame="sensor", warn=lambda m: None)
            acct = rec.accounting()
            heads = ", ".join(
                f"{c}: {h['stored_on_disk']} stored / {h['exposed_claimed']} exposed"
                for c, h in acct["heads"].items()
            )
            print(
                f"  {s.id:<14} {s.role:<7} complete={rec.complete} "
                f"duration={rec.journal.get('duration_s')}s  {heads}"
            )
            for cam in rec.heads:
                bad = [c for c in rec.check_chunks(cam) if not c.ok]
                for c in bad:
                    print(f"      ! {cam}/{c.npy.name}: {'; '.join(c.problems)}")
        except RecordingError as exc:
            print(f"  {s.id:<14} REJECTED: {exc}")
    target = ds.resolve(ds.m.target.geometry_file)
    print(f"  target {target}: {'present' if target.exists() else 'MISSING (run `board`)'}")
    return EXIT_OK


def cmd_run(a) -> int:
    from .pipeline import run

    return run(a.dataset, a.output, until=a.until, batch=a.batch, quiet=a.quiet)


def cmd_pilot_overrides(a) -> int:
    from . import inventory, pilot
    from .artifacts import Progress, load_stage
    from .config import load_dataset
    from .context import RunContext

    ds = load_dataset(a.dataset)
    if not ds.m.analysis.pilot_overrides:
        raise SystemExit("the manifest names no analysis.pilot_overrides file")
    ctx = RunContext(ds, Path(a.output), Progress(Path(a.output), True))
    if load_stage(ctx.run_dir, "inventory") is None:
        print("running inventory first (read-only on sources)")
        inventory.run(ctx)
    stills: dict[str, list[Path]] = {}
    for s in a.still or []:
        cam, path = s.split("=", 1)
        stills.setdefault(cam, []).append(Path(path))
    res = pilot.write(
        ctx, stills, ds.resolve(ds.m.analysis.pilot_overrides), force=a.force, note=a.note or ""
    )
    print("\n".join(res["report"]))
    print(
        f"wrote {ds.resolve(ds.m.analysis.pilot_overrides)} (status provisional; review at "
        f"the source_roi checkpoint)"
    )
    return EXIT_OK


def cmd_board(a) -> int:
    from . import targets
    from .config import load_dataset

    ds = load_dataset(a.dataset)
    out = ds.resolve(ds.m.target.geometry_file)
    squares = _parse_pair(a.squares, "--squares")
    inner = _parse_pair(a.inner_corners, "--inner-corners")
    board = targets.make_board(
        a.target_id,
        squares,
        inner,
        (a.pitch_mm, a.pitch_y_mm or a.pitch_mm),
        [s.id for s in ds.m.sessions if s.role in ("target", "validation")],
        {"source": a.source},
        a.pitch_uncertainty_mm,
        a.flatness_mm,
        a.printed_orientation,
    )
    dia = targets.diagram(board, out.with_suffix(".png"))
    print(
        json.dumps(
            {
                k: board[k]
                for k in (
                    "target_id",
                    "squares",
                    "inner_corners",
                    "pitch_mm",
                    "symmetric_180",
                    "orientation_note",
                )
            },
            indent=1,
        )
    )
    print(f"diagram: {dia}")
    if not a.yes:
        reply = input("Confirm this target geometry? [y/N] ").strip().lower()
        if reply != "y":
            print("not confirmed; nothing written")
            return EXIT_AWAITING_INPUT
    board = targets.confirm(board, a.by, a.method or "CLI confirmation", a.note or "")
    targets.save_board(out, board)
    print(f"wrote confirmed target {out}")
    return EXIT_OK


def cmd_review(a) -> int:
    from . import review, targets
    from .pipeline import _heads, open_run

    ctx = open_run(a.run)
    board = targets.load_board(ctx.dataset.resolve(ctx.dataset.m.target.geometry_file))
    p = review.build(ctx, a.checkpoint, _heads(ctx), board)
    review.index(ctx)
    print(p)
    return EXIT_OK


def cmd_decide(a, decision: str) -> int:
    from . import review
    from .pipeline import open_run

    ctx = open_run(a.run)
    rec = review.decide(ctx, a.checkpoint, decision, a.reviewer, a.notes or "")
    review.index(ctx)
    print(json.dumps(rec, indent=1))
    return EXIT_OK


def cmd_status(a) -> int:
    from . import review
    from .artifacts import read_json
    from .pipeline import open_run

    ctx = open_run(a.run)
    run = read_json(ctx.path("run.json"))
    print(f"{run['dataset_id']}: {run['status']} -- {run.get('status_detail', '')}")
    for p in sorted(ctx.path("stages").glob("*.json")):
        r = read_json(p)
        print(f"  stage {r['stage']:<11} done {r['completed']}  {r['fingerprint']}")
    for cp in review.CHECKPOINTS:
        s = review.decision_state(ctx, cp)
        print(f"  checkpoint {cp:<15} {s['state']}")
    return EXIT_OK


def cmd_fit(a) -> int:
    from .pipeline import open_run

    ctx = open_run(a.run)
    if ctx.cfg.development_only:
        print(
            "Real-data fitting is not run on this dataset: it is development_only (temporary "
            "pilot exception), and fitting/accuracy validation on real data is deferred until "
            "corrected recordings are supplied. The fitter is exercised on synthetic data by the "
            "test suite.",
            file=sys.stderr,
        )
        return EXIT_AWAITING_INPUT
    from . import review

    pending = [
        cp for cp in review.CHECKPOINTS if review.decision_state(ctx, cp)["state"] != "approved"
    ]
    if pending:
        print(f"fitting waits for approved checkpoints: {pending}", file=sys.stderr)
        return 6
    print("fit: not available in this delivery", file=sys.stderr)
    return EXIT_AWAITING_INPUT


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="trilobite-calibrate",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("inspect", help="read-only summary of a dataset manifest")
    s.add_argument("dataset", type=Path)
    s.set_defaults(fn=cmd_inspect)
    s = sub.add_parser("run", help="run / resume stages into a run directory")
    s.add_argument("dataset", type=Path)
    s.add_argument("--output", type=Path, required=True)
    s.add_argument(
        "--until",
        choices=[
            "inventory",
            "rois",
            "quality",
            "segments",
            "radiometry",
            "preprocess",
            "features",
            "coverage",
        ],
    )
    s.add_argument(
        "--batch",
        action="store_true",
        help="generate every gallery without pausing; never marks reviewed",
    )
    s.add_argument(
        "--resume", action="store_true", help="(default behaviour; accepted for clarity)"
    )
    s.add_argument("--quiet", action="store_true")
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("pilot-overrides", help="TEMPORARY: build the pilot-overrides file")
    s.add_argument("dataset", type=Path)
    s.add_argument("--output", type=Path, required=True, help="run directory (for inventory)")
    s.add_argument("--still", action="append", help="CAMERA=path/to/still.json (explicit only)")
    s.add_argument("--force", action="store_true")
    s.add_argument("--note")
    s.set_defaults(fn=cmd_pilot_overrides)
    s = sub.add_parser("board", help="board setup: define and confirm the target geometry")
    s.add_argument("dataset", type=Path)
    s.add_argument("--target-id", required=True)
    s.add_argument("--squares", required=True, help="squares along both axes, e.g. 6x4")
    s.add_argument("--inner-corners", required=True, help="inner corners, e.g. 5x3")
    s.add_argument("--pitch-mm", type=float, required=True)
    s.add_argument("--pitch-y-mm", type=float)
    s.add_argument("--pitch-uncertainty-mm", type=float)
    s.add_argument("--flatness-mm", type=float)
    s.add_argument("--printed-orientation")
    s.add_argument("--source", required=True, help="where the measurements come from")
    s.add_argument("--by", required=True)
    s.add_argument("--method")
    s.add_argument("--note")
    s.add_argument("--yes", action="store_true", help="confirm without the interactive prompt")
    s.set_defaults(fn=cmd_board)
    s = sub.add_parser("review", help="(re)build a checkpoint gallery")
    s.add_argument("run", type=Path)
    s.add_argument(
        "--checkpoint", required=True, choices=["source_roi", "cleaning_holds", "features"]
    )
    s.set_defaults(fn=cmd_review)
    for name in ("approve", "reject", "annotate"):
        s = sub.add_parser(name, help=f"record a {name} decision for a checkpoint")
        s.add_argument("run", type=Path)
        s.add_argument(
            "--checkpoint", required=True, choices=["source_roi", "cleaning_holds", "features"]
        )
        s.add_argument("--reviewer", required=True)
        s.add_argument("--notes")
        s.set_defaults(
            fn=lambda a, n=name: cmd_decide(
                a, {"approve": "approved", "reject": "rejected", "annotate": "annotated"}[n]
            )
        )
    s = sub.add_parser("status", help="stage and checkpoint status of a run")
    s.add_argument("run", type=Path)
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("fit", help="geometric fit (gated)")
    s.add_argument("run", type=Path)
    s.set_defaults(fn=cmd_fit)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except CalibrationError as exc:
        print(f"{exc.kind}: {exc}", file=sys.stderr)
        return exc.exit_status
    except (FileExistsError, ValueError) as exc:
        print(f"input_error: {exc}", file=sys.stderr)
        return EXIT_INPUT_ERROR
    except KeyboardInterrupt:
        print("interrupted: completed stages are recorded; rerun to resume", file=sys.stderr)
        return EXIT_INTERRUPTED
