"""Container hardening in docker/compose.yaml and the uid-0 refusal in ant-stack (GitLab #39).

- api, web, mcp, static and ingest drop every capability and set
  no-new-privileges (they run as the site uid and need none).
- caddy drops every capability but NET_BIND_SERVICE (its binary carries that
  file capability; without it exec fails under no-new-privileges).
- authelia gets no-new-privileges only (it drops to PUID/PGID itself).
- `check` refuses a site whose containers would run as uid 0.
"""
from __future__ import annotations

from pathlib import Path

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
    site = ant_stack.load_site(_write_site(tmp_path, run_as={'uid': 0, 'gid': 0}))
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
