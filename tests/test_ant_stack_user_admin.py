"""bin/ops/ant-stack and the admin page for local Authelia accounts (doc/DESIGN_user_admin.md, step 5).

Render: with auth.mode authelia and auth.user_admin not off, compose gets the accounts service (profile
`accounts`, internal network shared with the api only), the accounts secret goes to the api and accounts
only, the users folder only to authelia (through /config) and accounts, the api and serve configs get
accounts_url, and Authelia gets the two-factor rule and the TOTP issuer. Every other mode renders none of it.
The users file moves from authelia/ to authelia/users/ once, leaving a link. `check` verifies the rule,
the secret and the move. ant-supervisor starts ant-accounts on host installs only with both keys set.
"""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import os
import re
import sys

import pytest
import yaml

from tests.test_ant_stack_hardening import REPO, _deposit_site, _site, _write_site, ant_stack  # noqa: F401

import config


def _rendered(stack, name):
    return yaml.safe_load((stack / name).read_text())


def _render(ant_stack, site):
    ant_stack.ensure_secrets(site)
    return ant_stack.render(site, quiet=True)


def _mounts(service: dict) -> dict[str, dict]:
    return {mount['target']: mount for mount in service.get('volumes') or []}


def test_authelia_default_renders_the_accounts_service(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path)
    assert site['auth']['user_admin'] == 'two_factor'                 # the default from site.example.yaml
    stack = _render(ant_stack, site)
    state = tmp_path / 'state'
    assert (state / 'secrets' / 'accounts_secret').is_file()
    assert oct((state / 'secrets' / 'accounts_secret').stat().st_mode & 0o777) == '0o600'
    assert 'COMPOSE_PROFILES="mcp,authelia,accounts"' in (stack / '.env').read_text()
    compose = _rendered(stack, 'compose.site.yaml')
    services = compose['services']
    accounts = _mounts(services['accounts'])
    users_dir = str(state / 'authelia' / 'users')
    assert accounts['/var/lib/anthive/authelia/users']['source'] == users_dir
    assert not accounts['/var/lib/anthive/authelia/users'].get('read_only')
    assert accounts['/var/lib/anthive/accounts']['source'] == str(state / 'accounts')
    assert accounts['/etc/anthive/anthive.yaml']['source'] == str(stack / 'anthive.yaml')
    assert accounts['/etc/anthive/anthive.yaml']['read_only'] is True
    assert accounts['/var/lib/anthive/secrets/accounts_secret']['read_only'] is True
    assert '/var/lib/anthive' not in accounts                          # not the whole state_dir
    assert services['accounts']['networks'] == ['accounts']
    assert services['api']['networks'] == ['default', 'accounts']
    assert compose['networks'] == {'accounts': {'internal': True}}
    assert 'ANTHIVE_CONFIG_SHA' in services['accounts']['environment']


def test_accounts_secret_and_users_folder_reach_only_their_containers(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path)
    stack = _render(ant_stack, site)
    services = _rendered(stack, 'compose.site.yaml')['services']
    users_dir = str(tmp_path / 'state' / 'authelia' / 'users')
    secret_target = '/var/lib/anthive/secrets/accounts_secret'
    assert secret_target in _mounts(services['api'])
    for name in ('web', 'mcp', 'caddy', 'static', 'authelia'):
        assert secret_target not in _mounts(services[name]), name
    for name in ('api', 'web', 'mcp', 'caddy', 'static'):
        sources = {mount['source'] for mount in services[name].get('volumes') or [] if mount.get('type') == 'bind'}
        assert users_dir not in sources, name
        assert 'accounts' not in (services[name].get('networks') or []) or name == 'api', name
    # the api mounts state_dir whole but authelia/ (and with it users/) is hidden behind a tmpfs
    assert any(entry.startswith('/var/lib/anthive/authelia:') for entry in services['api']['tmpfs'])
    # Authelia reads the file through its /config folder (state_dir/authelia)
    assert _mounts(services['authelia'])['/config']['source'] == str(tmp_path / 'state' / 'authelia')


def test_rendered_configs_carry_the_page_settings(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path)
    stack = _render(ant_stack, site)
    serve, api = _rendered(stack, 'anthive.yaml'), _rendered(stack, 'anthive-api.yaml')
    ingest = _rendered(stack, 'anthive-ingest.yaml')
    assert serve['accounts_url'] == api['accounts_url'] == 'http://accounts:8095'
    assert serve['authelia_users_file'] == '/var/lib/anthive/authelia/users/users_database.yml'
    assert 'authelia_users_file' not in api and 'accounts_url' not in ingest
    assert serve['auth'] == {'mode': 'authelia', 'admins': ['boss'], 'user_admin': 'two_factor',
                             'reset_by_mail': False}
    settings = config.get_user_admin_settings(serve)
    assert settings == {'enabled': True, 'accounts_url': 'http://accounts:8095', 'mode': 'two_factor',
                        'reset_by_mail': False}


def test_reset_by_mail_follows_smtp(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path, auth={'smtp': {'address': 'submission://smtp.example.org:587'}})
    stack = _render(ant_stack, site)
    assert _rendered(stack, 'anthive.yaml')['auth']['reset_by_mail'] is True


def test_two_factor_rule_and_issuer(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path, site={'name': 'unit', 'public_url': 'https://anthive.example.org',
                                            'hostnames': ['alt.example.org']})
    _render(ant_stack, site)
    authelia = yaml.safe_load((tmp_path / 'state' / 'authelia' / 'configuration.yml').read_text())
    assert authelia['authentication_backend']['file']['path'] == '/config/users/users_database.yml'
    assert authelia['access_control']['default_policy'] == 'one_factor'
    assert authelia['access_control']['rules'] == [{
        'domain': ['anthive.example.org', 'alt.example.org'],
        'resources': ['^/admin/users([/?].*)?$', '^/api/admin/users([/?].*)?$'],
        'policy': 'two_factor'}]
    assert authelia['totp'] == {'issuer': 'anthive.example.org'}


@pytest.mark.parametrize('path,matches', [
    ('/admin/users', True), ('/admin/users?q=1', True), ('/admin/users/', True),
    ('/api/admin/users/jdoe/password', True), ('/api/admin/users', True),
    ('/admin/usersx', False), ('/admin/metadata', False), ('/api/admin/release/x', False),
])
def test_rule_resources_cover_the_page_and_nothing_else(ant_stack, path, matches):
    import re  # noqa: PLC0415
    assert any(re.match(pattern, path) for pattern in ant_stack.USER_ADMIN_RESOURCES) is matches


def test_one_factor_keeps_the_page_without_the_rule(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path, auth={'user_admin': 'one_factor'})
    stack = _render(ant_stack, site)
    authelia = yaml.safe_load((tmp_path / 'state' / 'authelia' / 'configuration.yml').read_text())
    assert 'rules' not in authelia['access_control']
    assert authelia['totp'] == {'issuer': 'anthive.example.org'}
    assert 'accounts' in _rendered(stack, 'compose.site.yaml')['services']
    assert _rendered(stack, 'anthive.yaml')['auth']['user_admin'] == 'one_factor'


@pytest.mark.parametrize('value', ['off', False])
def test_off_renders_no_page(tmp_path, ant_stack, value):
    site = _site(ant_stack, tmp_path, auth={'user_admin': value})
    assert site['auth']['user_admin'] == 'off'                       # a bare YAML `off` is false
    stack = _render(ant_stack, site)
    state = tmp_path / 'state'
    assert not (state / 'secrets' / 'accounts_secret').exists()
    assert 'COMPOSE_PROFILES="mcp,authelia"' in (stack / '.env').read_text()
    compose = _rendered(stack, 'compose.site.yaml')
    assert 'accounts' not in compose['services'] and 'networks' not in compose
    assert 'networks' not in compose['services']['api']
    for name in ('anthive.yaml', 'anthive-api.yaml'):
        rendered = _rendered(stack, name)
        assert 'accounts_url' not in rendered and 'authelia_users_file' not in rendered
        assert rendered['auth']['user_admin'] == 'off'
        assert config.get_user_admin_settings(rendered)['enabled'] is False
    authelia = yaml.safe_load((state / 'authelia' / 'configuration.yml').read_text())
    assert 'rules' not in authelia['access_control'] and 'totp' not in authelia
    # the users file still lives in its own folder
    assert (state / 'authelia' / 'users' / 'users_database.yml').is_file()


@pytest.mark.parametrize('mode', ['none', 'basic', 'trusted-proxy'])
def test_other_modes_render_nothing_of_it(tmp_path, ant_stack, mode):
    """Basic, trusted-proxy and none: no service, secret, network, config key or Authelia file. The auth block
    is what it was before the page existed."""
    overrides = {'auth': {'mode': mode}}
    if mode == 'trusted-proxy':
        overrides['ports'] = {'bind': '127.0.0.1'}
    site = _site(ant_stack, tmp_path, **overrides)
    stack = _render(ant_stack, site)
    state = tmp_path / 'state'
    assert not (state / 'secrets' / 'accounts_secret').exists()
    assert not (state / 'authelia' / 'users').exists() and not (state / 'accounts').exists()
    env = (stack / '.env').read_text()
    assert 'accounts' not in env and 'authelia' not in env.split('COMPOSE_PROFILES=')[1].splitlines()[0]
    compose = _rendered(stack, 'compose.site.yaml')
    assert 'accounts' not in compose['services'] and 'networks' not in compose
    for name in ant_stack._config_roles(site).values():
        rendered = _rendered(stack, name)
        assert rendered['auth'] == {'mode': mode, 'admins': ['boss']}, name
        assert 'accounts_url' not in rendered and 'authelia_users_file' not in rendered, name
    assert ant_stack._check_user_admin.__name__                       # present, but only called for authelia
    assert ant_stack.user_admin_rule_findings(site, None) == []


def test_unknown_user_admin_value_is_refused(tmp_path, ant_stack):
    with pytest.raises(ant_stack.SiteError, match='auth.user_admin'):
        _site(ant_stack, tmp_path, auth={'user_admin': 'sometimes'})


def test_user_admin_is_a_known_auth_key(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path, auth={'user_admin': 'one_factor'})
    assert site['_key_problems'] == []


def test_site_example_documents_user_admin():
    example = yaml.safe_load((REPO / 'site.example.yaml').read_text())
    assert example['auth']['user_admin'] == 'two_factor'


def test_compose_has_the_accounts_service_behind_its_own_profile():
    compose = yaml.safe_load((REPO / 'docker' / 'compose.yaml').read_text())
    accounts = compose['services']['accounts']
    assert accounts['profiles'] == ['accounts'] and accounts['command'] == ['accounts']
    assert '8095/health' in ' '.join(accounts['healthcheck']['test'])
    assert accounts['cap_drop'] == ['ALL']                            # the hardening of every app container


# ── the users file move ────────────────────────────────────────────────────────

def _old_layout(ant_stack, tmp_path):
    """A site rendered by the previous release: the users file directly in authelia/."""
    site = _site(ant_stack, tmp_path)
    _render(ant_stack, site)
    new = ant_stack.authelia_users_path(site)
    old = ant_stack.legacy_authelia_users_path(site)
    old.write_text(new.read_text().replace('boss:', 'boss:\n    # written by the old release', 1))
    os.chmod(old, 0o600)
    new.unlink()
    return site, old, new


def test_render_moves_the_users_file_and_leaves_a_link(tmp_path, ant_stack):
    site, old, new = _old_layout(ant_stack, tmp_path)
    before = old.read_bytes()
    assert ant_stack.users_file_move_state(site) == 'pending'
    ant_stack.render(site, quiet=True)
    assert new.read_bytes() == before                                  # moved, not re-seeded
    assert old.is_symlink() and os.readlink(old) == 'users/users_database.yml'
    assert old.read_bytes() == before                                  # an old Authelia still finds it
    assert ant_stack.users_file_move_state(site) == 'moved'
    ant_stack.render(site, quiet=True)                                 # once only
    assert new.read_bytes() == before and old.is_symlink()


def test_a_change_through_the_old_path_reaches_the_new_file(tmp_path, ant_stack):
    """lib/authelia_users follows the link: a rename onto the link would split the file in two."""
    site, old, new = _old_layout(ant_stack, tmp_path)
    ant_stack.render(site, quiet=True)
    sys.path.insert(0, str(REPO / 'lib'))
    import authelia_users as au  # noqa: PLC0415
    users_file = au.UsersFile(old)
    users_file.change(lambda users: au.set_profile(users, 'boss', displayname='Big Boss'), 'boss', 'cli')
    assert old.is_symlink()
    assert yaml.safe_load(new.read_text())['users']['boss']['displayname'] == 'Big Boss'


def test_two_real_files_stop_the_move(tmp_path, ant_stack):
    site, old, new = _old_layout(ant_stack, tmp_path)
    new.write_text('users: {}\n')
    assert ant_stack.users_file_move_state(site) == 'conflict'
    with pytest.raises(ant_stack.SiteError, match='two Authelia users files'):
        ant_stack.migrate_authelia_users_file(site)
    assert not old.is_symlink()                                        # nothing touched


def test_passwd_before_the_move_changes_the_file_authelia_reads(tmp_path, ant_stack):
    bcrypt = pytest.importorskip('bcrypt')
    site, old, new = _old_layout(ant_stack, tmp_path)
    path = site['_path'] if '_path' in site else tmp_path / 'site.yaml'
    assert ant_stack.cmd_passwd(argparse.Namespace(site=str(path), user='boss', password='a-long-password')) == 0
    assert not new.exists() and not old.is_symlink()                   # passwd promotes only auth.caddy
    digest = yaml.safe_load(old.read_text())['users']['boss']['password']
    assert bcrypt.checkpw(b'a-long-password', digest.encode())


def test_check_reports_the_pending_move_without_blocking_up(tmp_path, ant_stack):
    site, _old, _new = _old_layout(ant_stack, tmp_path)
    problems = ant_stack._check_user_admin(site)
    moves = [problem for problem in problems if getattr(problem, 'id', '') == 'users_file_move']
    assert len(moves) == 1 and 'ant-stack up' in moves[0]
    assert moves[0] not in ant_stack.blocking_for_up(problems)


# ── check ──────────────────────────────────────────────────────────────────────

def test_check_wants_the_rule_when_two_factor(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path)
    _render(ant_stack, site)
    assert ant_stack._check_user_admin(site) == []
    configuration = tmp_path / 'state' / 'authelia' / 'configuration.yml'
    doc = yaml.safe_load(configuration.read_text())
    doc['access_control'].pop('rules')
    configuration.write_text(yaml.safe_dump(doc))
    staged = ant_stack.staging_dir(site) / 'authelia' / 'configuration.yml'
    staged.write_text(yaml.safe_dump(doc))
    problems = ant_stack._check_user_admin(site)
    assert any('no two_factor rule' in problem for problem in problems)
    assert ant_stack.user_admin_rule_findings(site, None) == [
        "authelia/configuration.yml is missing (run `ant-stack render`)"]
    one_factor = _site(ant_stack, tmp_path, auth={'user_admin': 'one_factor'})
    assert ant_stack.user_admin_rule_findings(one_factor, yaml.safe_dump(doc)) == []


def test_check_wants_the_accounts_secret(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path)
    _render(ant_stack, site)
    (tmp_path / 'state' / 'secrets' / 'accounts_secret').unlink()
    problems = ant_stack._check_user_admin(site)
    assert any('missing secrets/accounts_secret' in problem for problem in problems)


def test_check_tells_where_enrolment_codes_go_without_smtp(tmp_path, ant_stack, capsys):
    site = _site(ant_stack, tmp_path)
    _render(ant_stack, site)
    capsys.readouterr()
    ant_stack._check_user_admin(site)
    out = capsys.readouterr().out
    assert 'notification.txt' in out and 'second factor' in out


def test_check_runs_the_user_admin_checks_in_authelia_mode_only(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path)
    _render(ant_stack, site)
    (tmp_path / 'state' / 'secrets' / 'accounts_secret').unlink()
    assert any('accounts_secret' in problem for problem in ant_stack.check(site, running=True))
    basic = _site(ant_stack, tmp_path, auth={'mode': 'basic'})
    assert not any('accounts_secret' in problem for problem in ant_stack.check(basic, running=True))


def test_secret_files_cover_the_moved_users_file(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path)
    _render(ant_stack, site)
    files = ant_stack.secret_files(site)
    assert ant_stack.authelia_users_path(site) in files
    assert tmp_path / 'state' / 'secrets' / 'accounts_secret' in files


# ── ant-supervisor (host installs) ─────────────────────────────────────────────

def _supervisor(tmp_path, monkeypatch, config_text: str):
    config_path = tmp_path / 'anthive.yaml'
    config_path.write_text(config_text)
    for key in list(os.environ):
        if key.startswith('ANTHIVE_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('ANTHIVE_CONFIG', str(config_path))
    monkeypatch.setenv('ANTHIVE_TMP_DIR', str(tmp_path / 'tmp'))
    # the supervisor makes unknown keys lenient in the shared config module: undo that after the test
    monkeypatch.setitem(config._UNKNOWN_KEYS_LENIENT, 'on', config._UNKNOWN_KEYS_LENIENT['on'])
    loader = importlib.machinery.SourceFileLoader('ant_supervisor_under_test', str(REPO / 'bin/ops/ant-supervisor'))
    spec = importlib.util.spec_from_loader('ant_supervisor_under_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_supervisor_starts_accounts_only_with_both_keys(tmp_path, monkeypatch):
    users = tmp_path / 'users_database.yml'
    both = _supervisor(tmp_path, monkeypatch, f"auth:\n  mode: authelia\naccounts_url: http://127.0.0.1:18095\n"
                                              f"authelia_users_file: {users}\n")
    assert both.accounts_service_args(both._USER_ADMIN, both._ACCOUNTS_USERS_FILE) == [
        '--host', '127.0.0.1', '--port', '18095']
    url_only = _supervisor(tmp_path, monkeypatch, "auth:\n  mode: authelia\naccounts_url: http://127.0.0.1:18095\n")
    assert url_only.accounts_service_args(url_only._USER_ADMIN, url_only._ACCOUNTS_USERS_FILE) is None
    off = _supervisor(tmp_path, monkeypatch, f"auth:\n  mode: authelia\n  user_admin: 'off'\n"
                                             f"accounts_url: http://127.0.0.1:18095\nauthelia_users_file: {users}\n")
    assert off.accounts_service_args(off._USER_ADMIN, off._ACCOUNTS_USERS_FILE) is None
    neither = _supervisor(tmp_path, monkeypatch, "rest_api_port: 18080\n")
    assert neither.accounts_service_args(neither._USER_ADMIN, neither._ACCOUNTS_USERS_FILE) is None


def test_the_move_flushes_both_folders_after_the_rename_and_after_the_link(tmp_path, ant_stack, monkeypatch):
    site, old, new = _old_layout(ant_stack, tmp_path)
    events = []
    real_replace = os.replace

    def replace(source, target):
        real_replace(source, target)
        events.append(('replace', os.path.basename(str(source)), os.path.basename(str(target))))

    monkeypatch.setattr(ant_stack.os, 'replace', replace)
    monkeypatch.setattr(ant_stack, 'fsync_dir', lambda path: events.append(('fsync', str(path))))
    assert ant_stack.migrate_authelia_users_file(site) is True
    moved = events.index(('replace', 'users_database.yml', 'users_database.yml'))
    linked = next(i for i, event in enumerate(events) if event[0] == 'replace' and event[1].endswith('.link'))
    after_move = {event[1] for event in events[moved + 1:linked] if event[0] == 'fsync'}
    assert {str(new.parent), str(old.parent)} <= after_move           # the file is in exactly one folder
    assert ('fsync', str(old.parent)) in events[linked + 1:]           # and the link is on disk
    assert old.is_symlink() and new.is_file()


# ── Caddy's proxy voucher for /admin/users (Mark, after the review) ───────────

def test_proxy_secret_reaches_only_caddy_and_the_api(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path)
    stack = _render(ant_stack, site)
    secret_path = tmp_path / 'state' / 'secrets' / 'proxy_secret'
    assert secret_path.is_file() and oct(secret_path.stat().st_mode & 0o777) == '0o600'
    value = secret_path.read_text().strip()
    assert len(value) == 64 and all(char in '0123456789abcdef' for char in value)   # safe in a Caddyfile
    compose = _rendered(stack, 'compose.site.yaml')
    services = compose['services']
    target = '/var/lib/anthive/secrets/proxy_secret'
    assert _mounts(services['api'])[target] == {'type': 'bind', 'source': str(secret_path), 'target': target,
                                                'read_only': True}
    assert services['caddy']['environment']['ANTHIVE_PROXY_SECRET'] == '${ANTHIVE_PROXY_SECRET}'
    for name, service in services.items():
        if name != 'api':
            assert target not in _mounts(service), name
            sources = {mount.get('source') for mount in service.get('volumes') or []}
            assert str(secret_path) not in sources, name
        if name != 'caddy':
            assert 'ANTHIVE_PROXY_SECRET' not in (service.get('environment') or {}), name
    env_file = stack / '.env'
    assert f'ANTHIVE_PROXY_SECRET="{value}"' in env_file.read_text()
    assert oct(env_file.stat().st_mode & 0o777) == '0o600'             # docker compose reads it on the host
    assert env_file in ant_stack.secret_files(site)
    # no rendered config carries the value (the api reads the bound file). The ingest container mounts all of
    # state_dir, as for every other secret: it is the operator's tool.
    for name in ant_stack._config_roles(site).values():
        text = (stack / name).read_text()
        assert value not in text and 'proxy_secret:' not in text, name
    assert value not in (stack / 'compose.site.yaml').read_text()
    # the api resolves the same value from inside its container layout
    assert config.read_proxy_secret({'state_dir': str(tmp_path / 'state')}) == value


def _caddy_snippets(caddyfile: str) -> dict[str, str]:
    """Top-level snippet name -> body."""
    return {match.group(1): match.group(2)
            for match in re.finditer(r'^\(([\w-]+)\) \{\n(.*?)^\}', caddyfile, flags=re.S | re.M)}


def _caddy_proxy_blocks(caddyfile: str) -> list[tuple[str, str]]:
    """(upstream, block body) of every `reverse_proxy <upstream> { ... }` and bare `reverse_proxy <upstream>`."""
    blocks = []
    for match in re.finditer(r'reverse_proxy (\S+)( \{\n)?', caddyfile):
        body = ''
        if match.group(2):
            indent = caddyfile[caddyfile.rindex('\n', 0, match.start()) + 1:match.start()]
            body = caddyfile[match.end():caddyfile.index(f'\n{indent}}}', match.end())]
        blocks.append((match.group(1), body))
    return blocks


def test_caddy_vouches_with_the_api_secret_only_towards_ant_serve():
    """ant-serve's proxy imports anthive_api_upstream (ANTHIVE_PROXY_SECRET), every ant-browse proxy imports
    anthive_browse_upstream (ANTHIVE_BROWSE_PROXY_SECRET), so the web container never receives the secret
    that opens the account page. No proxy uses the old shared snippet."""
    caddyfile = (REPO / 'config' / 'Caddyfile').read_text()
    snippets = _caddy_snippets(caddyfile)
    assert snippets['anthive_api_upstream'].strip() == 'header_up X-Anthive-Proxy "{$ANTHIVE_PROXY_SECRET:unset}"'
    assert snippets['anthive_browse_upstream'].strip() == (
        'header_up X-Anthive-Proxy "{$ANTHIVE_BROWSE_PROXY_SECRET:unset}"')
    assert 'anthive_upstream' not in snippets
    assert not re.search(r'import anthive_upstream\b', caddyfile)
    blocks = _caddy_proxy_blocks(caddyfile)
    api = [body for upstream, body in blocks if '$ANTHIVE_API_HOST' in upstream]
    browse = [body for upstream, body in blocks if '$ANTHIVE_BROWSE_HOST' in upstream]
    assert len(api) == 1 and len(browse) == 3
    assert all('import anthive_api_upstream' in body and 'anthive_browse_upstream' not in body for body in api)
    assert all('import anthive_browse_upstream' in body and 'anthive_api_upstream' not in body for body in browse)
    # the only other upstreams are Authelia and (in caddy-mcp.on) ant-mcp; neither gets a voucher
    others = [upstream for upstream, _ in blocks
              if '$ANTHIVE_API_HOST' not in upstream and '$ANTHIVE_BROWSE_HOST' not in upstream]
    assert others == ['{$ANTHIVE_AUTHELIA_HOST:localhost}:{$ANTHIVE_AUTHELIA_PORT:9091}']
    assert 'X-Anthive-Proxy' not in (REPO / 'config' / 'caddy-mcp.on').read_text()
    # the client's copy is dropped before any handler of the main listener
    main = caddyfile.split('{$ANTHIVE_LISTEN:', 1)[1]
    assert main.index('request_header -X-Anthive-Proxy') < main.index('handle_path /api/*')


def test_the_tools_listener_sends_no_voucher(tmp_path, ant_stack):
    """The rendered tools listener proxies to the api with X-Anthive-Internal and imports neither snippet:
    the account page refuses every request that carries the internal header."""
    tools = ant_stack.render_caddy_tools(_deposit_site(ant_stack, tmp_path))
    assert 'reverse_proxy {$ANTHIVE_API_HOST:api}' in tools
    assert 'X-Anthive-Proxy' not in tools.replace('request_header -X-Anthive-Proxy', '')
    assert 'import anthive_' not in tools


def test_web_never_learns_the_proxy_secret_on_a_users_page_site(tmp_path, ant_stack):
    """The variable the Caddyfile's ant-browse proxies send is not set for Caddy on a container site (it has
    no local_tools_trusted switch), and web has the secret neither in its environment nor in its mounts."""
    site = _site(ant_stack, tmp_path)
    stack = _render(ant_stack, site)
    secret_path = tmp_path / 'state' / 'secrets' / 'proxy_secret'
    value = secret_path.read_text().strip()
    snippets = _caddy_snippets((REPO / 'config' / 'Caddyfile').read_text())
    browse_variable = re.search(r'\{\$(\w+):unset\}', snippets['anthive_browse_upstream']).group(1)
    api_variable = re.search(r'\{\$(\w+):unset\}', snippets['anthive_api_upstream']).group(1)
    assert browse_variable != api_variable
    env_text = (stack / '.env').read_text()
    assert f'{api_variable}="{value}"' in env_text
    assert browse_variable not in env_text
    compose_text = (stack / 'compose.site.yaml').read_text()
    assert browse_variable not in compose_text
    services = _rendered(stack, 'compose.site.yaml')['services']
    assert set(services['caddy']['environment']) & {api_variable, browse_variable} == {api_variable}
    web = services['web']
    assert not any(value in str(item) or 'PROXY_SECRET' in str(item) for item in (web.get('environment') or {}).items())
    assert 'LOCAL_TOOLS_TRUSTED' not in str(web.get('environment') or {})
    for mount in web.get('volumes') or []:
        source = str(mount.get('source', ''))
        assert source != str(secret_path) and not source.endswith('/secrets') and source != str(tmp_path / 'state')
        assert 'proxy_secret' not in str(mount.get('target', ''))
    assert value not in (stack / 'anthive.yaml').read_text()


@pytest.mark.parametrize('value', ['off', False])
def test_off_has_no_proxy_secret(tmp_path, ant_stack, value):
    site = _site(ant_stack, tmp_path, auth={'user_admin': value})
    stack = _render(ant_stack, site)
    assert not (tmp_path / 'state' / 'secrets' / 'proxy_secret').exists()
    services = _rendered(stack, 'compose.site.yaml')['services']
    assert 'ANTHIVE_PROXY_SECRET' not in services['caddy']['environment']
    assert '/var/lib/anthive/secrets/proxy_secret' not in _mounts(services['api'])
    assert 'ANTHIVE_PROXY_SECRET' not in (stack / '.env').read_text()
    assert oct((stack / '.env').stat().st_mode & 0o777) == oct(ant_stack.CADDY_FILE_MODE)


@pytest.mark.parametrize('mode', ['none', 'basic', 'trusted-proxy'])
def test_other_modes_have_no_proxy_secret(tmp_path, ant_stack, mode):
    overrides = {'auth': {'mode': mode}}
    if mode == 'trusted-proxy':
        overrides['ports'] = {'bind': '127.0.0.1'}
    site = _site(ant_stack, tmp_path, **overrides)
    stack = _render(ant_stack, site)
    assert not (tmp_path / 'state' / 'secrets' / 'proxy_secret').exists()
    assert 'ANTHIVE_PROXY_SECRET' not in (stack / '.env').read_text()
    assert 'ANTHIVE_PROXY_SECRET' not in (stack / 'compose.site.yaml').read_text()
    assert oct((stack / '.env').stat().st_mode & 0o777) == oct(ant_stack.CADDY_FILE_MODE)


def test_check_wants_the_proxy_secret(tmp_path, ant_stack):
    site = _site(ant_stack, tmp_path)
    _render(ant_stack, site)
    assert not [p for p in ant_stack._check_user_admin(site) if 'proxy_secret' in p]
    secret_path = tmp_path / 'state' / 'secrets' / 'proxy_secret'
    secret_path.write_text('\n')
    assert any('secrets/proxy_secret' in problem for problem in ant_stack._check_user_admin(site))
    secret_path.unlink()
    problems = ant_stack.check(site, running=True)
    assert any('secrets/proxy_secret' in problem for problem in problems)
    assert any('secrets/proxy_secret' in problem for problem in ant_stack.blocking_for_up(problems))


def test_supervisor_gives_caddy_the_secret_ant_serve_reads_where_local_tools_are_trusted(tmp_path, monkeypatch):
    """A dev box with the account page on and local_tools_trusted left at its default (true) still hands Caddy
    the voucher, and ant-serve's non-creating read finds the same value in the same state_dir."""
    state_dir = tmp_path / 'state'
    supervisor = _supervisor(tmp_path, monkeypatch, f"state_dir: {state_dir}\nauth:\n  mode: authelia\n"
                                                    f"accounts_url: http://127.0.0.1:18095\n"
                                                    f"authelia_users_file: {tmp_path / 'users_database.yml'}\n")
    cfg = config.load_config()
    assert cfg.get('local_tools_trusted', True) is True
    assert config.read_proxy_secret(cfg) is None
    env = supervisor.caddy_proxy_secret_env(cfg, True)
    secret = env['ANTHIVE_PROXY_SECRET']
    assert len(secret) >= 32
    assert config.read_proxy_secret(cfg) == secret
    assert (state_dir / 'secrets' / 'proxy_secret').stat().st_mode & 0o777 == 0o600
    assert supervisor.caddy_proxy_secret_env(cfg, True) == env
    assert supervisor.caddy_proxy_secret_env(cfg, False) == {}


@pytest.mark.parametrize('trusted, browse_gets_it', [('true', False), ('false', True)])
def test_supervisor_gives_the_browse_voucher_only_on_a_shared_host(tmp_path, monkeypatch, trusted, browse_gets_it):
    """ANTHIVE_BROWSE_PROXY_SECRET (the variable of the Caddyfile's ant-browse proxies) is set only where
    ant-browse checks the voucher, local_tools_trusted false (GitLab #97), and then carries the same secret, so
    a shared host behaves as before. ANTHIVE_PROXY_SECRET (ant-serve's) is set in both cases."""
    state_dir = tmp_path / 'state'
    supervisor = _supervisor(tmp_path, monkeypatch, f"state_dir: {state_dir}\nlocal_tools_trusted: {trusted}\n"
                                                    "auth:\n  mode: authelia\n")
    cfg = config.load_config()
    env = supervisor.caddy_proxy_secret_env(cfg, True)
    secret = config.read_proxy_secret(cfg)
    assert env['ANTHIVE_PROXY_SECRET'] == secret
    if browse_gets_it:
        assert env['ANTHIVE_BROWSE_PROXY_SECRET'] == secret
    else:
        assert 'ANTHIVE_BROWSE_PROXY_SECRET' not in env
    assert set(env) <= {'ANTHIVE_PROXY_SECRET', 'ANTHIVE_BROWSE_PROXY_SECRET'}
