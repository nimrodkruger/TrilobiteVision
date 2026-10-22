"""The stills ledger: an append-only record that outlives a damaged sidecar.

A still is two files, and either can be lost or emptied after the recorder has
finished with it -- the right-hand stills of 22 October 2026 were zero bytes,
image and sidecar both, and with them went every record of what the image was.
The ledger is a third file, appended to rather than rewritten, with one JSON
object per line: the size and hash of the image and the geometry that mattered.
It lives in the session directory beside the camera folders and is not one of
the stills, so whatever happened to them did not necessarily happen to it.

Kept free of any import from `trilobite.recording` so that the writer can use
it: the recording package imports the writer, not the other way round.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

LEDGER_NAME = "captures.jsonl"


def sha256_of(path: Path, block: int = 8 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(block):
            h.update(chunk)
    return h.hexdigest()


def append_ledger(session_dir: Path | str, row: dict[str, Any]) -> bool:
    """Append one line about a saved still to the session's ledger.

    The ledger exists because a sidecar can be lost or emptied after the fact,
    and then the still has no record of what it is. A line here carries the
    file's size and hash and the geometry that mattered, in a file that is
    appended to rather than rewritten and that lives beside the stills but is
    not one of them. Returns False rather than raising: losing a ledger line
    must not lose the still.
    """
    try:
        path = Path(session_dir) / LEDGER_NAME
        line = (json.dumps(row, default=str, sort_keys=True) + "\n").encode("utf-8")
        with open(path, "ab") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        return True
    except Exception:                                      # noqa: BLE001
        log.exception("could not append to the capture ledger in %s", session_dir)
        return False
