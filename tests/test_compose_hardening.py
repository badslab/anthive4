"""Container hardening in docker/compose.yaml and the uid-0 refusal in ant-stack (GitLab #39).

- api, web, mcp, static and ingest drop every capability and set
  no-new-privileges (they run as the site uid and need none).
- caddy drops every capability but NET_BIND_SERVICE (its binary carries that
  file capability; without it exec fails under no-new-privileges).
- authelia gets no-new-privileges only (it drops to PUID/PGID itself).
- every command that writes under state_dir or starts a container refuses a
  site whose containers would run as uid 0 or gid 0 (`load_site`), not only
  `check`: `sudo ant-stack ingest` used to run the ingest container as root.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from tests.test_ant_stack_artefacts import _write_site, ant_stack  # noqa: F401
from tests.test_ant_stack_problem_scope import _fake_docker

REPO = Path(__file__).resolve().parent.parent
NO_NEW_PRIVILEGES = 'no-new-privileges:true'


def _services() -> dict:
    return yaml.safe_load((REPO / 'docker' / 'compose.yaml').read_text())['services']


def test_app_services_drop_every_capability():
    services = _services()
    for name in ('static', 'api', 'web', 'mcp', 'ingest'):
        service = services[name]
        assert service['cap_drop'] == ['ALL'], name
        assert NO_NEW_PRIVILEGES in service['security_opt'], name
        assert 'cap_add' not in service, name


def test_caddy_keeps_only_net_bind_service():
    caddy = _services()['caddy']
    assert caddy['cap_drop'] == ['ALL'] and caddy['cap_add'] == ['NET_BIND_SERVICE']
    assert NO_NEW_PRIVILEGES in caddy['security_opt']


def test_authelia_has_no_new_privileges():
    authelia = _services()['authelia']
    assert NO_NEW_PRIVILEGES in authelia['security_opt']
    assert 'cap_drop' not in authelia          # su-exec to PUID/PGID needs SETUID/SETGID/CHOWN


def test_check_refuses_root_containers(tmp_path, ant_stack, monkeypatch):
    site = ant_stack.load_site(_write_site(tmp_path, run_as={'uid': 0, 'gid': 0}), allow_root=True)
    ant_stack.ensure_secrets(site)
    _fake_docker(monkeypatch, ant_stack, missing_images=())
    problems = ant_stack.check(site, running=True)
    root = [p for p in problems if getattr(p, 'id', '') == 'run_as_root']
    assert len(root) == 1 and 'uid 0' in root[0]
    assert root[0] in ant_stack.blocking_for_up(problems)


def test_check_accepts_a_normal_uid(tmp_path, ant_stack, monkeypatch):
    site = ant_stack.load_site(_write_site(tmp_path))
    ant_stack.ensure_secrets(site)
    _fake_docker(monkeypatch, ant_stack, missing_images=())
    assert not [p for p in ant_stack.check(site, running=True) if getattr(p, 'id', '') == 'run_as_root']


ROOT_REFUSED_COMMANDS = [
    ['ingest', '--', 'ant', 'sync', 'pull'],
    ['watch', '--', '--once'],
    ['publish-library', '--no-push'],
    ['up', '--no-wait'],
    ['init'],
    ['check', '--running'],
    ['render'],
    ['pull'],
    ['logs'],
    ['restart', 'api'],
    ['ps'],
    ['down'],
    ['passwd', 'boss', '--password', 'a-long-password'],
]


def _run_main(ant_stack, monkeypatch, site_yaml: Path, argv: list[str]) -> tuple[int, list]:
    """Run ant-stack's main() with docker, compose and exec replaced by recorders."""
    started: list = []
    monkeypatch.setattr(sys, 'argv', ['ant-stack', '--site', str(site_yaml), *argv])
    monkeypatch.setattr(ant_stack, 'run_compose', lambda site, *args, **kwargs: started.append(args) or 0)
    monkeypatch.setattr(ant_stack.os, 'execvpe', lambda *args: started.append(args))
    _fake_docker(monkeypatch, ant_stack, missing_images=())
    return ant_stack.main(), started


@pytest.mark.parametrize('argv', ROOT_REFUSED_COMMANDS, ids=lambda argv: argv[0])
def test_every_command_refuses_root_containers(tmp_path, ant_stack, monkeypatch, capsys, argv):
    """`sudo ant-stack ingest` (watch, publish-library, ...) without run_as stops before it renders or
    starts anything (GitLab #39)."""
    site_yaml = _write_site(tmp_path, run_as={'uid': 0, 'gid': 0},
                            services={'dataset_deposit': True}, s3={'enabled': True, 'bucket': 'b'})
    code, started = _run_main(ant_stack, monkeypatch, site_yaml, argv)
    assert code == 2
    assert 'would run as root (uid 0, gid 0)' in capsys.readouterr().err
    assert started == []
    assert not (tmp_path / 'state' / 'stack').exists()          # nothing rendered as root


def test_sudo_without_run_as_is_refused_and_gid_0_alone_too(tmp_path, ant_stack, monkeypatch):
    monkeypatch.setattr(ant_stack.os, 'getuid', lambda: 0)
    monkeypatch.setattr(ant_stack.os, 'getgid', lambda: 0)
    with pytest.raises(ant_stack.SiteError, match='uid 0, gid 0'):
        ant_stack.load_site(_write_site(tmp_path))
    with pytest.raises(ant_stack.SiteError, match=r'root \(gid 0\)'):
        ant_stack.load_site(_write_site(tmp_path, run_as={'uid': 1000, 'gid': 0}))
    # sudo with run_as naming the store owner is fine (docker may need sudo on the host)
    site = ant_stack.load_site(_write_site(tmp_path, run_as={'uid': 1000, 'gid': 1000}))
    assert (site['_uid'], site['_gid']) == (1000, 1000)


def test_build_and_config_path_still_work_for_root(tmp_path, ant_stack, monkeypatch, capsys):
    site_yaml = _write_site(tmp_path, run_as={'uid': 0, 'gid': 0})
    code, started = _run_main(ant_stack, monkeypatch, site_yaml, ['config-path'])
    assert code == 0 and started == []
    assert capsys.readouterr().out.strip().endswith('anthive.yaml')
