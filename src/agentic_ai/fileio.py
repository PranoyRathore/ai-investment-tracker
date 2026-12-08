"""Atomic file writes.

A file is written to a temporary name in the same folder and then renamed over the target,
so a reader (the ingestion worker, a later pipeline run) sees either the old file or the
complete new one, never a half-written file left by an interrupted run. The temporary name
starts with a dot and ends in .tmp, so the ingestion worker never picks it up.
"""

import os
import time
from pathlib import Path


def replace_file(tmp: Path, path: Path, attempts: int = 5) -> None:
    # On Windows a rename fails while another process has the target open; retry briefly.
    for attempt in range(attempts):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.2 * (attempt + 1))


def atomic_write_bytes(path: Path, data: bytes) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        replace_file(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return path


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8", newline: str | None = None) -> Path:
    """Like Path.write_text, but atomic. `newline=""` keeps line endings exactly as given."""
    if newline is None:
        text = text.replace("\n", os.linesep) if os.linesep != "\n" else text
    return atomic_write_bytes(path, text.encode(encoding))
