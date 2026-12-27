"""Write a file without following a planted symlink.

Audit 2026-12-21 (loop-memory 0.4.28).

``open(path, "w")`` **follows** a symlink.  An export writes a bundle
of files at predictable names (``MEMORY.md``, ``pages/<slug>.md``,
``index.md``, …), so a symlink planted at one of those names receives
the content and the bundle ends up wherever the link points -- outside
the directory the operator chose, and possibly over a file that has
nothing to do with the export.

Writing through a temporary file in the same directory and renaming
it into place fixes both halves:

* ``os.replace`` **replaces** the destination path, so a symlink
  there is removed instead of followed;
* the file appears whole or not at all, so an interrupted export
  leaves the previous file rather than a half-written one.

The temporary name is created with ``O_EXCL`` (so a link planted at
*that* name cannot be followed either) and with mode ``0666``, so the
process umask decides the permissions exactly as a plain write would.
"""
from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, TextIO

__all__ = ["atomic_writer", "write_text_atomic"]


def _temp_sibling(target: Path) -> Path:
    """An unpredictable sibling path for *target*."""
    return target.parent / (
        f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    )


@contextmanager
def atomic_writer(
    path: str | Path,
    *,
    encoding: str = "utf-8",
) -> Iterator[TextIO]:
    """Open *path* for writing through a temporary sibling file.

    The file is renamed into place when the block ends normally, and
    the temporary file is removed when it does not.
    """
    target = Path(path)
    directory = target.parent
    directory.mkdir(parents=True, exist_ok=True)
    tmp_path = _temp_sibling(target)
    fd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    handle: TextIO | None = None
    try:
        handle = os.fdopen(fd, "w", encoding=encoding)
        yield handle
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        # os.replace() replaces the destination *path*: a symlink
        # sitting there is removed, not followed.
        os.replace(tmp_path, target)
    finally:
        if handle is not None:
            try:
                handle.close()
            except OSError:  # pragma: no cover - defensive
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def write_text_atomic(
    path: str | Path,
    text: str,
    *,
    encoding: str = "utf-8",
) -> None:
    """Write *text* to *path* atomically and without following a link."""
    with atomic_writer(path, encoding=encoding) as handle:
        handle.write(text)
