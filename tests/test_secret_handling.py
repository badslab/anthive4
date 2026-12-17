"""Secrets stay out of argv and are written atomically (GitLab #78).

- ant-stack `_write_secret` renames a 0600 temp file over the target, so
  Authelia (watching users_database.yml) never reads a truncated file.
- `check` warns while secrets/initial-passwords.txt lingers.
- ant-adduser `--password-stdin` hashes in-process (bcrypt) and writes the
  users database atomically; no authelia binary, no password in argv.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_ant_stack_artefacts import _write_site, ant_stack  # noqa: F401

REPO = Path(__file__).resolve().parent.parent


def test_write_secret_replaces_the_file_atomically(tmp_path, ant_stack):
    target = tmp_path / 'secrets' / 'users_database.yml'
    assert ant_stack._write_secret(target, 'first') is True
    inode = target.stat().st_ino
    assert ant_stack._write_secret(target, 'second') is False          # no overwrite without the flag
    assert ant_stack._write_secret(target, 'second', overwrite=True) is True
    assert target.read_text() == 'second\n'
    assert target.stat().st_ino != inode                               # a new file renamed in, not truncated
    assert target.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in target.parent.iterdir()) == ['users_database.yml']   # no temp file left


def test_check_warns_about_old_initial_passwords(tmp_path, ant_stack, capsys):
    site = ant_stack.load_site(_write_site(tmp_path))
    ant_stack.ensure_secrets(site)
    path = site['_state'] / 'secrets' / 'initial-passwords.txt'
    assert path.exists()
    assert 'delete secrets/initial-passwords.txt' in capsys.readouterr().out
    assert ant_stack._check_initial_passwords(site) is None              # fresh: no warning yet
    old = time.time() - 10 * 86400
    os.utime(path, (old, old))
    assert 'still holds initial passwords' in ant_stack._check_initial_passwords(site)
    path.unlink()
    assert ant_stack._check_initial_passwords(site) is None


def test_adduser_password_stdin_hashes_in_process(tmp_path):
    pytest.importorskip('ruamel.yaml')
    bcrypt = pytest.importorskip('bcrypt')
    users = tmp_path / 'users_database.yml'
    users.write_text('users:\n  boss:\n    displayname: Boss\n    password: x\n    email: boss@example.org\n'
                     '    groups: [admins]\n')
    os.chmod(users, 0o600)
    result = subprocess.run(
        [sys.executable, str(REPO / 'bin' / 'ops' / 'ant-adduser'), 'jane.doe@example.org', '-f', str(users),
         '--url', 'https://anthive.example.org/', '--password-stdin'],
        input='Chosen-pass-123\n', capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    import yaml  # noqa: PLC0415
    data = yaml.safe_load(users.read_text())
    digest = data['users']['jd']['password']
    assert digest.startswith('$2b$')
    assert bcrypt.checkpw(b'Chosen-pass-123', digest.encode())
    assert data['users']['boss']['email'] == 'boss@example.org'          # others untouched
    assert users.stat().st_mode & 0o777 == 0o600
    # no temp file left; the lock file of lib/authelia_users.py stays (it is never removed)
    assert sorted(p.name for p in tmp_path.iterdir()) == ['users_database.yml', 'users_database.yml.lock']


def test_adduser_refuses_an_empty_stdin_password(tmp_path):
    pytest.importorskip('ruamel.yaml')
    users = tmp_path / 'users_database.yml'
    users.write_text('users: {}\n')
    result = subprocess.run(
        [sys.executable, str(REPO / 'bin' / 'ops' / 'ant-adduser'), 'jo@example.org', '-f', str(users),
         '--password-stdin'], input='\n', capture_output=True, text=True, timeout=60)
    assert result.returncode != 0 and 'empty password' in result.stderr
