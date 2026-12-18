"""ant-stack writes secrets and rendered configs durably (GitLab #85).

`_write_secret` (site secrets, secrets/users.yaml, secrets/initial-passwords.txt)
and `_atomic_write` (every rendered config, Caddy snippet and .env) go through
`lib/durable_io`: a temp file with a unique name, fsync, rename, then an fsync
of the folder, so a power loss after the rename cannot leave an empty file.
The mode is set explicitly (0600 for secrets, the caller's mode for renders).

Authelia's users file is written by `lib/authelia_users.UsersFile`, which
already fsyncs the temp file and the folder (`tests/test_authelia_users.py`).
"""
from __future__ import annotations

import os
from pathlib import Path

from tests.test_ant_stack_artefacts import ant_stack  # noqa: F401


def _record_fsyncs(monkeypatch) -> list[str]:
    """Patch os.fsync to record the path behind every descriptor it flushes."""
    synced: list[str] = []
    real_fsync = os.fsync

    def recording_fsync(fd: int) -> None:
        try:
            synced.append(os.readlink(f'/proc/self/fd/{fd}'))
        except OSError:
            synced.append(f'<fd {fd}>')
        real_fsync(fd)

    monkeypatch.setattr(os, 'fsync', recording_fsync)
    return synced


def test_write_secret_fsyncs_the_folder_after_the_rename(tmp_path, ant_stack, monkeypatch):
    synced = _record_fsyncs(monkeypatch)
    target = tmp_path / 'secrets' / 'internal_secret'
    assert ant_stack._write_secret(target, 'value') is True
    assert target.read_text() == 'value\n'
    assert target.stat().st_mode & 0o777 == 0o600
    assert str(target.parent) in synced, synced


def test_atomic_write_fsyncs_file_and_folder_and_sets_the_mode(tmp_path, ant_stack, monkeypatch):
    synced = _record_fsyncs(monkeypatch)
    target = tmp_path / 'stack' / 'anthive-api.yaml'
    target.parent.mkdir()
    target.write_text('old\n')
    os.chmod(target, 0o644)
    ant_stack._atomic_write(target, b'new\n', 0o600)
    assert target.read_bytes() == b'new\n'
    assert target.stat().st_mode & 0o777 == 0o600
    assert str(target.parent) in synced, synced
    # the data was flushed before the rename: a file in the folder was fsynced, not only the folder
    assert any(Path(path).parent == target.parent for path in synced if path != str(target.parent)), synced
    assert sorted(p.name for p in target.parent.iterdir()) == ['anthive-api.yaml']


def test_a_stale_temp_file_of_the_same_pid_does_not_block_a_write(tmp_path, ant_stack):
    """The old writers used the fixed name .<name>.<pid>.tmp: a leftover with a reused pid made
    _write_secret fail (O_EXCL). durable_io picks a unique name."""
    target = tmp_path / 'secrets' / 'users.yaml'
    target.parent.mkdir()
    stale = target.parent / f".{target.name}.{os.getpid()}.tmp"
    stale.write_text('left over from a crash\n')
    assert ant_stack._write_secret(target, 'boss: hash', overwrite=True) is True
    assert target.read_text() == 'boss: hash\n'
    ant_stack._atomic_write(target, b'boss: other\n', 0o600)
    assert target.read_text() == 'boss: other\n'
