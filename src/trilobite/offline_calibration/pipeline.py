"""Dependency graph, fingerprints, resume and review gates.

A stage's fingerprint covers its config subset, the package code version,
its upstream stages' fingerprints and the identity of the extra inputs it
reads (overrides, target, annotations). A completed stage is skipped on
resume only if its recorded fingerprint matches; any change re-runs it and
everything downstream, and makes affected review decisions stale.

Supervised policy: the runner continues through independent computation but
records each checkpoint gallery as `pending`; committed downstream work
(fitting, export) refuses to start until the checkpoints it depends on are
approved for the current fingerprints. Batch policy generates every gallery
without pausing and can never mark anything human-reviewed.
"""

from __future__ import annotations

import time
import traceback
from pathlib import Path
from typing import Any

from . import ANALYSIS_SCHEMA_VERSION
from .artifacts import (
    Progress,
    RunLock,
    code_fingerprint,
    complete_stage,
    environment_record,
    fingerprint,
    load_stage,
    read_json,
    sha256_file,
    write_json,
)
from .config import Dataset, load_dataset
from .context import RunContext
from .contracts import (
    EXIT_AWAITING_INPUT,
    EXIT_AWAITING_REVIEW,
    EXIT_OK,
    CalibrationError,
    InputError,
)

STAGES = [
    "inventory",
    "rois",
    "quality",
    "segments",
    "radiometry",
    "preprocess",
    "features",
    "coverage",
]
GATE_AFTER = {"rois": "source_roi", "preprocess": "cleaning_holds", "coverage": "features"}


def _file_id(p: Path | None) -> str | None:
    if p is None or not Path(p).exists():
        return None
    return sha256_file(Path(p))


def stage_inputs(ctx: RunContext, stage: str) -> dict[str, Any]:
    a = ctx.cfg
    ds = ctx.dataset
    if stage == "inventory":
        files = []
        for s in ds.m.sessions:
            p = ds.resolve(s.path)
            if p.exists():
                for f in sorted(p.rglob("*")):
                    if f.is_file():
                        st = f.stat()
                        files.append((str(f.relative_to(p)), st.st_size, st.st_mtime_ns))
            files.append(("__session__", s.model_dump()))
        return {"admission": a.admission.model_dump(), "files": files}
    if stage == "rois":
        return {
            "overrides": _file_id(ds.resolve(a.pilot_overrides)),
            "aperture_fraction": a.detection.aperture_fraction,
        }
    if stage in ("quality", "radiometry"):
        return {"quality": a.quality.model_dump()}
    if stage == "segments":
        return {
            "quality": a.quality.model_dump(),
            "overrides": _file_id(ds.resolve(a.segmentation_overrides)),
        }
    if stage == "preprocess":
        return {
            "cands": a.preprocessing_candidates,
            "mode": a.motion_mode,
            "cap": a.max_views_per_session,
        }
    if stage == "features":
        return {
            "detection": a.detection.model_dump(),
            "target": _file_id(ds.resolve(ds.m.target.geometry_file)),
            "anchors": _file_id(ds.resolve(a.manual_anchors)),
        }
    if stage == "coverage":
        return {"split": a.split_fractions, "seed": a.random_seed}
    raise KeyError(stage)


def stage_fingerprint(ctx: RunContext, stage: str, upstream: dict[str, str]) -> str:
    deps = STAGES[: STAGES.index(stage)]
    return fingerprint(
        {
            "stage": stage,
            "schema": ANALYSIS_SCHEMA_VERSION,
            "code": code_fingerprint(),
            "inputs": stage_inputs(ctx, stage),
            "upstream": {d: upstream.get(d) for d in deps[-1:]},
        }
    )


def _run_stage(ctx: RunContext, stage: str) -> dict[str, Any]:
    from . import (
        features,
        inventory,
        preprocessing,
        quality,
        radiometry,
        rois,
        segmentation,
        selection,
        targets,
    )

    if stage == "inventory":
        return inventory.run(ctx)
    if stage == "rois":
        return rois.run(ctx)
    heads = rois.available_heads(ctx)
    if stage == "quality":
        return quality.run(
            ctx,
            {h: rois.load_masks(ctx, *h) for h in heads},
            {h: rois.load_roi(ctx, *h)["boxes_obj"] for h in heads},
        )
    if stage == "segments":
        return segmentation.run(ctx, heads)
    if stage == "radiometry":
        return radiometry.run(ctx, heads)
    if stage == "preprocess":
        return preprocessing.run(ctx, heads)
    if stage == "features":
        board = targets.load_board(ctx.dataset.resolve(ctx.dataset.m.target.geometry_file))
        return features.run(ctx, heads, board)
    if stage == "coverage":
        return {
            "coverage": selection.coverage(ctx, heads),
            "split": selection.make_split(ctx),
            "diversity_views": len(selection.view_diversity(ctx)),
        }
    raise KeyError(stage)


def _outputs(stage: str) -> list[str]:
    return {
        "inventory": ["inventory.sqlite", "source-manifest.json"],
        "rois": ["lattice/"],
        "quality": ["quality.sqlite"],
        "segments": ["segments.json"],
        "radiometry": ["references/"],
        "preprocess": ["views.json", "stacks/"],
        "features": ["observations.sqlite"],
        "coverage": ["coverage/", "split.json"],
    }[stage]


def write_run_record(ctx: RunContext, status: str, detail: str = "", **extra: Any) -> None:
    p = ctx.path("run.json")
    prev = read_json(p) if p.exists() else {}
    rec = {
        **prev,
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "run_id": prev.get("run_id") or Path(ctx.run_dir).name,
        "dataset_manifest": str(ctx.dataset.source),
        "dataset_id": ctx.dataset.m.dataset_id,
        "config": ctx.dataset.raw(),
        "code": code_fingerprint(),
        "environment": prev.get("environment") or environment_record(),
        "development_only": ctx.cfg.development_only,
        "review_policy": ctx.cfg.review_policy,
        "status": status,
        "status_detail": detail,
        "updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
        **extra,
    }
    if not prev.get("created"):
        rec["created"] = rec["updated"]
    write_json(p, rec)


def check_compatible(ctx: RunContext) -> None:
    p = ctx.path("run.json")
    if not p.exists():
        return
    prev = read_json(p)
    if prev.get("dataset_id") != ctx.dataset.m.dataset_id:
        raise InputError(
            f"{ctx.run_dir} belongs to dataset {prev.get('dataset_id')!r}, not "
            f"{ctx.dataset.m.dataset_id!r}. Use a new --output directory."
        )


def run(
    manifest: Path, output: Path, until: str | None = None, batch: bool = False, quiet: bool = False
) -> int:
    ds = load_dataset(manifest)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    ctx = RunContext(ds, output, Progress(output, quiet), batch=batch)
    check_compatible(ctx)
    from . import review, targets

    with RunLock(output):
        write_run_record(ctx, "running")
        fps: dict[str, str] = {}
        stop = STAGES.index(until) + 1 if until else len(STAGES)
        ran, skipped, errors = [], [], []
        for stage in STAGES[:stop]:
            fp = stage_fingerprint(ctx, stage, fps)
            rec = load_stage(output, stage)
            if rec and rec["fingerprint"] == fp:
                skipped.append(stage)
                fps[stage] = fp
            else:
                t0 = time.time()
                try:
                    summary = _run_stage(ctx, stage)
                except CalibrationError as exc:
                    write_run_record(ctx, exc.kind, str(exc), failed_stage=stage)
                    _write_error(ctx, stage, exc)
                    return exc.exit_status
                except Exception as exc:  # noqa: BLE001 - numerical failure, recorded
                    write_run_record(
                        ctx, "numerical_failure", f"{stage}: {exc}", failed_stage=stage
                    )
                    _write_error(ctx, stage, exc)
                    raise
                summary["seconds"] = round(time.time() - t0, 1)
                complete_stage(output, stage, fp, summary, _outputs(stage))
                fps[stage] = fp
                ran.append(stage)
            gate = GATE_AFTER.get(stage)
            if gate:
                heads = _heads(ctx)
                board = (
                    targets.load_board(ds.resolve(ds.m.target.geometry_file))
                    if gate == "features"
                    else None
                )
                if stage in ran or not ctx.path("reviews", gate, "index.html").exists():
                    review.build(ctx, gate, heads, board)
        review.index(ctx)
        states = {cp: review.decision_state(ctx, cp)["state"] for cp in review.CHECKPOINTS}
        pending = [cp for cp, s in states.items() if s not in ("approved",)]
        board_ok = (
            targets.load_board(ds.resolve(ds.m.target.geometry_file)) is not None
            if ds.resolve(ds.m.target.geometry_file).exists()
            else False
        )
        if not board_ok:
            detail = (
                "target geometry not confirmed: run `board` before metric association; "
                "features ran with local indices only"
            )
            write_run_record(
                ctx, "awaiting_input", detail, ran=ran, skipped=skipped, checkpoints=states
            )
            review.index(ctx)
            return EXIT_AWAITING_INPUT
        if pending and stop == len(STAGES):
            detail = (
                f"computation complete through `coverage`; review checkpoints "
                f"{', '.join(pending)} are {', '.join(states[c] for c in pending)}. "
                f"Fitting waits for approval"
                + ("; batch mode cannot mark checkpoints reviewed" if batch else "")
            )
            write_run_record(
                ctx, "awaiting_review", detail, ran=ran, skipped=skipped, checkpoints=states
            )
            review.index(ctx)
            return EXIT_AWAITING_REVIEW
        write_run_record(
            ctx,
            "complete" if stop == len(STAGES) else f"stopped_after_{until}",
            "",
            ran=ran,
            skipped=skipped,
            checkpoints=states,
            errors=errors,
        )
        review.index(ctx)
        return EXIT_OK


def _heads(ctx: RunContext) -> list[tuple[str, str]]:
    from .rois import available_heads

    return available_heads(ctx)


def _write_error(ctx: RunContext, stage: str, exc: BaseException) -> None:
    p = ctx.path("errors.json")
    prev = read_json(p) if p.exists() else []
    prev.append(
        {
            "stage": stage,
            "kind": getattr(exc, "kind", "numerical_failure"),
            "message": str(exc),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "traceback": traceback.format_exc()[-4000:],
        }
    )
    write_json(p, prev)


def open_run(run_dir: Path, quiet: bool = True) -> RunContext:
    run_dir = Path(run_dir)
    p = run_dir / "run.json"
    if not p.exists():
        raise InputError(f"{run_dir} is not a run directory (no run.json)")
    ds: Dataset = load_dataset(Path(read_json(p)["dataset_manifest"]))
    return RunContext(ds, run_dir, Progress(run_dir, quiet))
