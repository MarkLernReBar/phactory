"""Publish a complete local artifact without overwriting an existing file."""

import os
from pathlib import Path
import tempfile


def write_new_file(out: Path, data: bytes) -> None:
    fd, temporary = tempfile.mkstemp(dir=out.parent, prefix=f".{out.name}.", suffix=".partial")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, out)  # atomic, and fails if ``out`` exists
        except FileExistsError:
            raise FileExistsError(f"{out} already exists. "
                                  "Choose a new output path.") from None
    finally:
        os.unlink(temporary)
