"""Durable file writes: temp file, fsync, rename, fsync of the directory.

``os.replace`` alone is atomic but not durable: after a power loss the new
name can point at a file whose data never reached the disk (a zero-length
journal, GitLab #18). Every write whose loss or truncation would stop or
corrupt the store goes through these helpers (GitLab #85):

- :func:`durable_write_bytes` / :func:`durable_write_text`: a new file
  written in full next to the target, fsynced, renamed over the target, and
  the directory fsynced.
- :func:`durable_replace`: rename an existing, complete file over a target
  (fsync of the file first, then of both directories).
- :func:`fsync_file`, :func:`fsync_dir`: the two primitives.

Directory fsync is skipped silently where the platform or filesystem does not
support it (``EINVAL`` on some network filesystems); a file fsync error is
raised.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Optional, Union

PathLike = Union[str, Path]


def fsync_file(path: PathLike) -> None:
    """Flush one file's data and metadata to disk."""
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_dir(path: PathLike) -> None:
    """Flush a directory entry table (a rename or unlink in it) to disk."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EBADF):
            raise
    finally:
        os.close(fd)


def durable_write_bytes(path: PathLike, data: bytes, partial: Optional[PathLike] = None) -> None:
    """Write ``data`` to ``path`` so that after a crash ``path`` holds either the old or the new content."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = Path(partial) if partial is not None else target.with_name(f'.{target.name}.partial')
    with open(temp, 'wb') as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, target)
    fsync_dir(target.parent)


def durable_write_text(path: PathLike, text: str, partial: Optional[PathLike] = None,
                       encoding: str = 'utf-8') -> None:
    """:func:`durable_write_bytes` for text."""
    durable_write_bytes(path, text.encode(encoding), partial)


def durable_replace(source: PathLike, target: PathLike) -> None:
    """Rename the complete file ``source`` over ``target`` durably (same filesystem)."""
    source, target = Path(source), Path(target)
    fsync_file(source)
    os.replace(source, target)
    fsync_dir(target.parent)
    if source.parent != target.parent:
        fsync_dir(source.parent)
