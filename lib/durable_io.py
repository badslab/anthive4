"""Durable file writes: temp file, fsync, rename, fsync of the directory.

``os.replace`` alone is atomic but not durable: after a power loss the new
name can point at a file whose data never reached the disk (a zero-length
journal, GitLab #18). Every write whose loss or truncation would stop or
corrupt the store goes through these helpers (GitLab #85):

- :func:`durable_write_bytes` / :func:`durable_write_text`: a new file
  written in full next to the target under a unique name, fsynced, renamed
  over the target, and the directory fsynced. The target's permission bits
  are kept (a 0600 secret stays 0600) unless ``mode`` says otherwise.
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
import tempfile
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


def _default_mode(target: Path) -> int:
    """The target's permission bits, or for a new file what ``open()`` would give (0666 less the umask)."""
    try:
        return target.stat().st_mode & 0o7777
    except FileNotFoundError:
        return 0o666 & ~_umask()


def _umask() -> int:
    """The process umask, read without changing it (``os.umask`` is process-wide and not thread-safe)."""
    try:
        for line in Path('/proc/self/status').read_text().splitlines():
            if line.startswith('Umask:'):
                return int(line.split()[1], 8)
    except (OSError, ValueError, IndexError):
        pass
    return 0o022


def durable_write_bytes(path: PathLike, data: bytes, partial: Optional[PathLike] = None,
                        mode: Optional[int] = None) -> None:
    """Write ``data`` to ``path`` so that after a crash ``path`` holds either the old or the new content.

    Args:
        path: The target. Its folder is created when missing.
        data: The complete new content.
        partial: A fixed temp name, for callers that hold a lock on the target. By default the temp file
            gets a unique name (``tempfile.mkstemp`` in the target's folder), so two writers never share it.
        mode: Permission bits of the result. Default: the existing target's bits (a 0600 file stays
            0600), or 0666 less the umask for a new file.

    The temp file is removed when the write fails; the target is then unchanged.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    final_mode = _default_mode(target) if mode is None else mode
    if partial is None:
        handle, temp_name = tempfile.mkstemp(prefix=f'.{target.name}.', suffix='.partial', dir=str(target.parent))
        temp = Path(temp_name)
    else:
        temp = Path(partial)
        handle = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(handle, final_mode)
        with os.fdopen(handle, 'wb') as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, target)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise
    fsync_dir(target.parent)


def durable_write_text(path: PathLike, text: str, partial: Optional[PathLike] = None,
                       encoding: str = 'utf-8', mode: Optional[int] = None) -> None:
    """:func:`durable_write_bytes` for text."""
    durable_write_bytes(path, text.encode(encoding), partial, mode=mode)


def durable_replace(source: PathLike, target: PathLike) -> None:
    """Rename the complete file ``source`` over ``target`` durably (same filesystem)."""
    source, target = Path(source), Path(target)
    fsync_file(source)
    os.replace(source, target)
    fsync_dir(target.parent)
    if source.parent != target.parent:
        fsync_dir(source.parent)


def break_hard_link(path: PathLike) -> bool:
    """Give ``path`` its own inode when another name shares it (``st_nlink > 1``), before an in-place writer
    (DuckDB opened read-write) touches it: copy the file next to it under a unique name, fsync, rename the
    copy over ``path``. The other names keep the old inode untouched (the hard-link invariant of lib/CLAUDE.md;
    a dataset adopted from another site's store on the same host, doc/DESIGN_shared_bucket.md, or an archived
    version). Returns True when a copy was made, False when ``path`` was already the only name (or is absent).

    The caller holds the file's writer lock; a reader that has the old inode open keeps reading the old
    content until it reopens the name (ant-serve: release and restore around the write).
    """
    import shutil  # noqa: PLC0415

    target = Path(path)
    try:
        info = target.stat()
    except FileNotFoundError:
        return False
    if info.st_nlink <= 1:
        return False
    handle, temp_name = tempfile.mkstemp(prefix=f'.{target.name}.', suffix='.unlink', dir=str(target.parent))
    os.close(handle)
    temp = Path(temp_name)
    try:
        shutil.copy2(target, temp)
        os.chmod(temp, info.st_mode & 0o7777)
        durable_replace(temp, target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return True
