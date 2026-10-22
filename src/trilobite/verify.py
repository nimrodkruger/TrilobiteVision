"""Check a session directory for damage, before or after it is copied.

    trilobite-verify PATH                    sizes, journals, sidecars, ledger
    trilobite-verify PATH --write-checksums  also write SHA256SUMS per recording
    trilobite-verify PATH --checksums        also verify SHA256SUMS (after a copy)

PATH is a session directory, a data root holding several, or one recording.

Why this exists: the recorder verifies every file's size when it writes it, and
the 22 October 2026 pilot still came back with a chunk 14 % short and two
stills of zero bytes. Whatever shortened them happened after the recorder had
finished -- a copy off the SSD, a sync client, a pulled cable -- so the check
that finds them has to be one that can be run on the far side of that. Run it
on the rig before unplugging, and again on the desktop after copying.

Exit status is 0 when nothing is wrong and 1 otherwise, so it can gate a script.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .recording import provenance
from .recording.reader import validate_chunk
from .storage.ledger import LEDGER_NAME, sha256_of

STILL_SUFFIXES = (".npy", ".png", ".tif", ".tiff", ".jpg")
RECORDING_MARKERS = ("recording.json", provenance.INTENT_NAME, provenance.ABORT_NAME)


def _is_recording(d: Path) -> bool:
    if any((d / m).exists() for m in RECORDING_MARKERS):
        return True
    return any(d.glob("*/rec_*.npy")) or any(d.glob("*/burst_*.npy")) \
        or (d.name.startswith(("rec_", "burst_")) and d.is_dir())


def verify_recording(d: Path, checksums: bool = False,
                     write_checksums: bool = False) -> list[str]:
    problems: list[str] = []
    journal = d / "recording.json"
    if not journal.exists():
        why = ""
        abort = d / provenance.ABORT_NAME
        if abort.exists():
            try:
                why = " Aborted: " + json.loads(abort.read_text())["reason"]
            except Exception:                              # noqa: BLE001
                why = " (an abort marker exists but cannot be read)"
        elif (d / provenance.INTENT_NAME).exists():
            why = " It was armed and never completed."
        problems.append(f"no recording.json.{why}")
    elif journal.stat().st_size == 0:
        problems.append("recording.json is zero bytes")
    else:
        try:
            j = json.loads(journal.read_text(encoding="utf-8"))
            if not j.get("complete", j.get("kind") == "burst"):
                problems.append(f"the journal says the recording is incomplete "
                                f"({j.get('stop_reason')})")
        except Exception as exc:                           # noqa: BLE001
            problems.append(f"recording.json is unreadable: {exc}")

    for npy in sorted(d.glob("*/*.npy")):
        idx = npy.with_suffix(".index.json")
        if not idx.exists() or idx.stat().st_size == 0:
            problems.append(f"{npy.relative_to(d)}: no readable index beside it")
            continue
        try:
            check = validate_chunk(npy, json.loads(idx.read_text(encoding="utf-8")))
        except Exception as exc:                           # noqa: BLE001
            problems.append(f"{npy.relative_to(d)}: cannot be checked ({exc})")
            continue
        for p in check.problems:
            problems.append(f"{npy.relative_to(d)}: {p}")

    manifest = d / provenance.INTEGRITY_NAME
    if manifest.exists() and manifest.stat().st_size:
        try:
            files = json.loads(manifest.read_text())["files"]
            for rel, row in files.items():
                p = d / rel
                if not p.exists():
                    problems.append(f"{rel}: was written by the recorder and is now missing")
                elif p.stat().st_size != row["bytes"]:
                    problems.append(
                        f"{rel}: the recorder left it at {row['bytes']} bytes and it "
                        f"is now {p.stat().st_size}")
        except Exception as exc:                           # noqa: BLE001
            problems.append(f"{provenance.INTEGRITY_NAME} is unreadable: {exc}")
    elif journal.exists():
        problems.append(f"no {provenance.INTEGRITY_NAME} (a recording from before "
                        f"it existed, or it was lost)")

    sums = d / provenance.CHECKSUM_NAME
    if write_checksums:
        lines = []
        for p in sorted(x for x in d.rglob("*") if x.is_file() and x.name != sums.name):
            lines.append(f"{sha256_of(p)}  {p.relative_to(d).as_posix()}")
        sums.write_text("\n".join(lines) + "\n", encoding="utf-8")
    elif checksums:
        if not sums.exists():
            problems.append(f"no {provenance.CHECKSUM_NAME} to verify against")
        else:
            for line in sums.read_text(encoding="utf-8").splitlines():
                digest, _, rel = line.partition("  ")
                p = d / rel
                if not p.exists():
                    problems.append(f"{rel}: listed in {sums.name} and missing")
                elif sha256_of(p) != digest:
                    problems.append(f"{rel}: content differs from {sums.name}")
    return problems


def verify_stills(session: Path) -> list[str]:
    problems: list[str] = []
    manifest = session / "session.json"
    if not manifest.exists():
        problems.append("session.json is missing")
    elif manifest.stat().st_size == 0:
        problems.append("session.json is zero bytes")

    ledger: dict[str, dict[str, Any]] = {}
    lpath = session / LEDGER_NAME
    if lpath.exists():
        for n, line in enumerate(lpath.read_text(encoding="utf-8").splitlines(), 1):
            try:
                row = json.loads(line)
            except ValueError:
                problems.append(f"{LEDGER_NAME} line {n} is not valid JSON")
                continue
            if row.get("stage") == "image":
                ledger[row["file"]] = row

    seen: set[str] = set()
    for cam_dir in sorted(p for p in session.iterdir() if p.is_dir()
                          and not _is_recording(p)):
        for stub in sorted(cam_dir.glob("*.FAILED")):
            problems.append(f"{cam_dir.name}/{stub.name}: a save the recorder "
                            f"reported as failed")
        for img in sorted(p for p in cam_dir.iterdir() if p.suffix in STILL_SUFFIXES):
            rel = f"{cam_dir.name}/{img.name}"
            seen.add(img.name)
            size = img.stat().st_size
            if size == 0:
                problems.append(f"{rel}: zero bytes")
            side = img.with_suffix(".json")
            if not side.exists():
                problems.append(f"{rel}: no sidecar")
            elif side.stat().st_size == 0:
                problems.append(f"{side.name}: sidecar is zero bytes")
            row = ledger.get(img.name)
            if row is None:
                continue
            if size != row.get("bytes"):
                problems.append(f"{rel}: {size} bytes now, {row.get('bytes')} when saved")
            elif size and sha256_of(img) != row.get("sha256"):
                problems.append(f"{rel}: content differs from the ledger's hash")
    for name in sorted(set(ledger) - seen):
        problems.append(f"{name}: in the ledger and not on disk")
    return problems


def verify_path(root: Path, checksums: bool = False,
                write_checksums: bool = False) -> dict[str, list[str]]:
    """{label: [problems]} for everything under `root`. Empty lists are clean."""
    root = Path(root)
    out: dict[str, list[str]] = {}
    sessions = [root] if (root / "session.json").exists() or (root / LEDGER_NAME).exists() \
        else sorted(p for p in root.glob("session_*") if p.is_dir())
    for s in sessions:
        out[f"{s.name} (stills)"] = verify_stills(s)
    recs: set[Path] = set()
    for base in (sessions or [root]):
        if _is_recording(base):
            recs.add(base)
        else:
            recs.update(p for p in base.iterdir() if p.is_dir() and _is_recording(p))
    for r in sorted(recs):
        out[r.name] = verify_recording(r, checksums, write_checksums)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="trilobite-verify", description=__doc__.split("\n\n")[0])
    ap.add_argument("path", type=Path)
    ap.add_argument("--checksums", action="store_true",
                    help="verify SHA256SUMS in each recording")
    ap.add_argument("--write-checksums", action="store_true",
                    help="write SHA256SUMS in each recording (slow: reads everything)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)
    if not args.path.exists():
        print(f"{args.path}: no such path", file=sys.stderr)
        return 2
    report = verify_path(args.path, args.checksums, args.write_checksums)
    bad = {k: v for k, v in report.items() if v}
    if args.json:
        print(json.dumps({"ok": not bad, "problems": report}, indent=2))
    else:
        for label, problems in report.items():
            print(f"{'FAIL' if problems else 'ok  '}  {label}")
            for p in problems:
                print(f"        - {p}")
        print(f"\n{len(bad)} of {len(report)} item(s) have problems"
              if bad else f"\nall {len(report)} item(s) clean")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
