"""Caddy under a strict umask, and `up` noticing a crash-looping Caddy (scratch-site check of 2.50.0).

With umask 077 `stack/caddy` was created 0700; Caddy runs as root without capabilities and could not read
its snippets, so it crash-looped while `up` printed the site URL (Caddy has no healthcheck, `--wait`
counted it as started) and `check`'s advice (`render`) did not reset the folder mode.
"""
from __future__ import annotations

import argparse
import os
import subprocess

import pytest

from tests.test_ant_stack_artefacts import _site, ant_stack  # noqa: F401


def test_render_makes_the_caddy_folder_listable_under_a_strict_umask(tmp_path, ant_stack, capsys):
    old = os.umask(0o077)
    try:
        site = _site(ant_stack, tmp_path)
        stack = ant_stack.render(site, quiet=True)
    finally:
        os.umask(old)
    for folder in (stack / 'caddy', ant_stack.staging_dir(site) / 'caddy'):
        assert folder.stat().st_mode & 0o777 == ant_stack.CADDY_DIR_MODE, folder
    capsys.readouterr()
    ant_stack._check_caddy_readable(site)
    assert 'Caddy may not be able to read' not in capsys.readouterr().err


def test_render_resets_a_caddy_folder_left_at_0700(tmp_path, ant_stack, capsys):
    site = _site(ant_stack, tmp_path)
    stack = ant_stack.render(site, quiet=True)
    os.chmod(stack / 'caddy', 0o700)
    ant_stack._check_caddy_readable(site)
    assert 'folder needs o+rx' in capsys.readouterr().err
    ant_stack.render(site, quiet=True)                               # what check's warning tells the admin
    assert (stack / 'caddy').stat().st_mode & 0o777 == 0o755


def _fake_docker(monkeypatch, ant_stack, samples):
    """compose ps -q caddy answers one id; docker inspect answers the given (status, restarts) in turn."""
    answers = iter(samples)

    def fake_run(command, **kwargs):
        if command[:2] == ['docker', 'compose'] and 'ps' in command:
            return subprocess.CompletedProcess(command, 0, stdout='abc123\n', stderr='')
        if command[:2] == ['docker', 'inspect']:
            status, count = next(answers)
            return subprocess.CompletedProcess(command, 0, stdout=f'{status} {count}\n', stderr='')
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')

    monkeypatch.setattr(ant_stack.subprocess, 'run', fake_run)


@pytest.mark.parametrize('samples, crashed', [
    ([('running', 0), ('running', 0)], False),
    ([('running', 0), ('restarting', 3)], True),
    ([('running', 2), ('running', 4)], True),                        # caught between two restarts
    ([('running', 0), ('exited', 0)], True),
])
def test_caddy_crash_reason(tmp_path, ant_stack, monkeypatch, samples, crashed):
    site = _site(ant_stack, tmp_path)
    _fake_docker(monkeypatch, ant_stack, samples)
    slept = []
    reason = ant_stack.caddy_crash_reason(site, settle=5, sleep=slept.append)
    assert slept == [5]
    assert bool(reason) is crashed, reason


def test_caddy_crash_reason_never_blocks_on_a_docker_error(tmp_path, ant_stack, monkeypatch):
    site = _site(ant_stack, tmp_path)
    monkeypatch.setattr(ant_stack.subprocess, 'run',
                        lambda command, **kwargs: subprocess.CompletedProcess(command, 1, stdout='', stderr='x'))
    slept = []
    assert ant_stack.caddy_crash_reason(site, sleep=slept.append) is None
    assert slept == []                                               # no wait when there is nothing to watch


def test_up_fails_when_caddy_crash_loops(tmp_path, ant_stack, monkeypatch):
    site = _site(ant_stack, tmp_path)
    monkeypatch.setattr(ant_stack, 'load_site', lambda path: site)
    monkeypatch.setattr(ant_stack, 'site_path', lambda args: tmp_path / 'site.yaml')
    monkeypatch.setattr(ant_stack, 'check', lambda site, running=False: [])
    monkeypatch.setattr(ant_stack, 'run_compose', lambda site, *args, check=True: 0)
    monkeypatch.setattr(ant_stack, 'caddy_crash_reason', lambda site: 'state restarting, 3 restart(s) in 8 s')
    args = argparse.Namespace(site=str(tmp_path / 'site.yaml'), no_wait=False, wait_timeout=60, pull=False)
    with pytest.raises(ant_stack.SiteError, match='caddy is not staying up'):
        ant_stack.cmd_up(args)
    monkeypatch.setattr(ant_stack, 'caddy_crash_reason', lambda site: None)
    assert ant_stack.cmd_up(args) == 0


def test_api_gate_keeps_the_port_in_the_original_url():
    """`{http.request.host}` drops the port, so Authelia's `rd=` after an /api/* 401 pointed at port 443."""
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / 'config' / 'caddy-auth.dev').read_text()
    assert '{http.request.hostport}{http.request.uri}' in text
    assert '{http.request.host}{http.request.uri}' not in text
