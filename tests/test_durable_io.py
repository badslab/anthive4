"""lib/durable_io: whole-file replacement that keeps permission bits and cleans up (GitLab #85)."""
from __future__ import annotations

import os
import stat

import pytest

import durable_io
import metadata


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_a_secret_stays_0600(tmp_path):
    secret = tmp_path / 'users_database.yml'
    secret.write_text('old\n')
    secret.chmod(0o600)
    durable_io.durable_write_text(secret, 'new\n')
    assert secret.read_text() == 'new\n'
    assert _mode(secret) == 0o600


def test_a_new_file_gets_the_umask_default_or_the_given_mode(tmp_path):
    current = os.umask(0o022)
    try:
        durable_io.durable_write_text(tmp_path / 'plain.txt', 'x')
    finally:
        os.umask(current)
    assert _mode(tmp_path / 'plain.txt') == 0o644
    durable_io.durable_write_text(tmp_path / 'private.txt', 'x', mode=0o600)
    assert _mode(tmp_path / 'private.txt') == 0o600


def test_a_failed_write_leaves_the_target_and_no_temp_file(tmp_path, monkeypatch):
    target = tmp_path / 'state.json'
    target.write_text('old')

    def refuse(*_args, **_kwargs):
        raise OSError('disk full')

    monkeypatch.setattr(durable_io.os, 'replace', refuse)
    with pytest.raises(OSError):
        durable_io.durable_write_text(target, 'new')
    assert target.read_text() == 'old'
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ['state.json']


def test_the_temp_name_is_unique_per_write(tmp_path, monkeypatch):
    seen = []
    real_replace = os.replace

    def record(source, target):
        seen.append(os.path.basename(source))
        real_replace(source, target)

    monkeypatch.setattr(durable_io.os, 'replace', record)
    durable_io.durable_write_text(tmp_path / 'a.json', 'one')
    durable_io.durable_write_text(tmp_path / 'a.json', 'two')
    assert len(set(seen)) == 2
    assert all(name.startswith('.a.json.') for name in seen)
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ['a.json']


def test_atomic_write_text_is_durable_and_never_writes_into_a_linked_inode(tmp_path, monkeypatch):
    md = tmp_path / 'X.md'
    md.write_text('v1\n')
    md.chmod(0o640)
    archived = tmp_path / 'X.v1.md'
    os.link(md, archived)
    synced = []
    monkeypatch.setattr(durable_io, 'fsync_dir', lambda path: synced.append(path))
    metadata.atomic_write_text(md, 'v2\n')
    assert md.read_text() == 'v2\n'
    assert archived.read_text() == 'v1\n'
    assert _mode(md) == 0o640
    assert synced == [tmp_path]
    metadata.atomic_write_text(tmp_path / 'new.md', 'x')
    assert _mode(tmp_path / 'new.md') == 0o644
