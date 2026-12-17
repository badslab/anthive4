"""ant-adduser, ant-edituser and `ant-stack passwd` write the users file through lib/authelia_users.py
(doc/DESIGN_user_admin.md step 2): one set of rules, the file lock, the re-check and the audit log.

Synthetic users files only.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.test_ant_stack_hardening import _write_site
from tests.test_deploy_config import ant_stack  # noqa: F401

pytest.importorskip('ruamel.yaml')
bcrypt = pytest.importorskip('bcrypt')

REPO = Path(__file__).resolve().parent.parent
ADDUSER = REPO / 'bin' / 'ops' / 'ant-adduser'
EDITUSER = REPO / 'bin' / 'ops' / 'ant-edituser'

USERS = """\
# hand-written header
users:
  boss:
    displayname: Boss
    password: "$2b$12$bosshashbosshashbosshashbosshashbosshashbosshashbossh"
    email: boss@example.org
    groups: [admins]
  jd:
    displayname: Jane Doe
    password: "$2b$12$janehashjanehashjanehashjanehashjanehashjanehashjaneh"
    email: jane.doe@example.org
    groups: [users]
"""


@pytest.fixture
def users(tmp_path):
    path = tmp_path / 'authelia' / 'users' / 'users_database.yml'
    path.parent.mkdir(parents=True)
    path.write_text(USERS)
    return path


def _env(**extra):
    env = {key: value for key, value in os.environ.items() if not key.startswith('ANTHIVE_')}
    env.update(extra)
    return env


def _run(script, *args, stdin='', env=None):
    return subprocess.run([sys.executable, str(script), *map(str, args)], input=stdin, capture_output=True,
                          text=True, timeout=120, env=env or _env())


def _doc(path):
    return yaml.safe_load(path.read_text())['users']


def _audit(users):
    log = users.parent.parent.parent / 'accounts' / 'audit.log'
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def test_adduser_generates_a_20_character_bcrypt_password(users):
    result = _run(ADDUSER, 'carlo.rossi@example.org', '-f', users, '--url', 'https://anthive.example.org/')
    assert result.returncode == 0, result.stderr
    entry = _doc(users)['cr']
    password = next(line.split()[1] for line in result.stdout.splitlines() if line.strip().startswith('password:'))
    assert len(password) == 20 and password.isalnum()
    assert entry['password'].startswith('$2b$12$') and bcrypt.checkpw(password.encode(), entry['password'].encode())
    assert entry['groups'] == ['users'] and entry['disabled'] is False and entry['displayname'] == 'Carlo Rossi'
    assert 'stays valid until you change it' in result.stdout
    assert 'https://anthive.example.org/authelia/settings' in result.stdout
    assert users.read_text().startswith('# hand-written header')        # formatting kept
    (line,) = _audit(users)                                              # stack layout: <state>/accounts/audit.log
    assert (line['source'], line['action'], line['target']) == ('cli', 'add', 'cr')
    assert password not in json.dumps(line) and entry['password'] not in json.dumps(line)


@pytest.mark.parametrize('args, message', [
    (['x@example.org', '-u', 'internal'], 'reserved'),
    (['x@example.org', '-u', 'a' * 33], 'login is 1 to 32'),
    (['not-an-email'], 'not a valid e-mail'),
    (['jane.doe@example.org'], 'already has an account (jd)'),
    (['JANE.DOE@example.org', '-u', 'other'], 'already has an account (jd)'),
])
def test_adduser_refusals(users, args, message):
    before = users.read_bytes()
    result = _run(ADDUSER, *args, '-f', users)
    assert result.returncode != 0 and message in result.stderr, result.stderr
    assert users.read_bytes() == before


def test_adduser_force_resets_the_password_only(users):
    result = _run(ADDUSER, 'jane.doe@example.org', '-f', users, '--force', '--password-stdin',
                  stdin='Chosen-pass-123\n')
    assert result.returncode == 0, result.stderr
    entry = _doc(users)['jd']
    assert bcrypt.checkpw(b'Chosen-pass-123', entry['password'].encode())
    assert entry['groups'] == ['users'] and entry['email'] == 'jane.doe@example.org'
    assert _audit(users)[0]['changes'] == {'password': 'reset'}


def test_adduser_uses_the_configured_users_file(users):
    result = _run(ADDUSER, 'kim@example.org', env=_env(ANTHIVE_AUTHELIA_USERS_FILE=str(users)))
    assert result.returncode == 0, result.stderr
    assert 'kim' in _doc(users)


def test_edituser_disable_enable_and_the_last_admin(users):
    result = _run(EDITUSER, 'jd', '--disable', '-f', users)
    assert result.returncode == 0, result.stderr
    assert _doc(users)['jd']['disabled'] is True
    listing = _run(EDITUSER, '--list', '-f', users)
    assert 'disabled' in listing.stdout and 'yes' in listing.stdout
    assert _run(EDITUSER, 'jane.doe@example.org', '--enable', '-f', users).returncode == 0
    assert _doc(users)['jd']['disabled'] is False
    for args in (['boss', '--disable'], ['boss', '--remove-group', 'admins'], ['boss', '--set-groups', 'users']):
        before = users.read_bytes()
        result = _run(EDITUSER, *args, '-f', users)
        assert result.returncode != 0 and 'without an enabled admin' in result.stderr, args
        assert users.read_bytes() == before
    assert [line['action'] for line in _audit(users)] == ['disable', 'enable']


@pytest.mark.parametrize('args, message', [
    (['jd', '--email', 'not-an-email'], 'not a valid e-mail'),
    (['jd', '--email', 'BOSS@example.org'], 'already has an account (boss)'),
    (['jd', '--name', 'bad\x07name'], 'display name'),
    (['jd', '--disable', '--enable'], 'not allowed with'),
])
def test_edituser_validates(users, args, message):
    before = users.read_bytes()
    result = _run(EDITUSER, *args, '-f', users)
    assert result.returncode != 0 and message in result.stderr, result.stderr
    assert users.read_bytes() == before


def test_edituser_reset_password_and_groups(users):
    result = _run(EDITUSER, 'jd', '--reset-password', '--add-group', 'curators', '-f', users)
    assert result.returncode == 0, result.stderr
    password = next(line.split(':', 1)[1].strip() for line in result.stdout.splitlines() if 'NEW PASSWORD' in line)
    entry = _doc(users)['jd']
    assert len(password) == 20 and bcrypt.checkpw(password.encode(), entry['password'].encode())
    assert entry['groups'] == ['users', 'curators']
    (line,) = _audit(users)
    assert line['changes']['password'] == 'reset' and password not in json.dumps(line)


def test_listusers_wrapper_still_lists(users):
    result = subprocess.run(['bash', str(REPO / 'bin' / 'ops' / 'ant-listusers'), '-f', str(users)],
                            capture_output=True, text=True, timeout=60,
                            env={**_env(), 'PATH': f"{Path(sys.executable).parent}:{os.environ['PATH']}"})
    # ant-listusers execs ant-edituser through its uv shebang; where uv is missing that is not this test's concern
    if result.returncode != 0 and 'uv' in result.stderr:
        pytest.skip('uv not on PATH')
    assert result.returncode == 0, result.stderr
    assert 'jane.doe@example.org' in result.stdout


def test_ant_stack_passwd_goes_through_the_lock_and_the_audit(tmp_path, ant_stack):
    path = _write_site(tmp_path, auth={'mode': 'authelia', 'admins': ['boss'],
                                       'users': [{'name': 'boss', 'groups': ['admins']}]})
    site = ant_stack.load_site(path)
    ant_stack.ensure_secrets(site)
    ant_stack.render(site, quiet=True)
    users_path = ant_stack.authelia_users_path(site)
    text = users_path.read_text()
    users_path.write_text('# kept\n' + text)
    assert ant_stack.cmd_passwd(argparse.Namespace(site=str(path), user='boss', password='a-long-password')) == 0
    assert users_path.read_text().startswith('# kept\n')
    digest = yaml.safe_load(users_path.read_text())['users']['boss']['password']
    assert bcrypt.checkpw(b'a-long-password', digest.encode())
    assert users_path.with_name('users_database.yml.lock').exists()
    lines = [json.loads(line) for line in ant_stack.accounts_audit_log(site).read_text().splitlines()]
    assert [(line['source'], line['action']) for line in lines] == [('ant-stack', 'seed'), ('ant-stack', 'password')]
    assert 'a-long-password' not in ant_stack.accounts_audit_log(site).read_text()


def test_seeding_adds_new_users_only_and_keeps_changes(tmp_path, ant_stack):
    path = _write_site(tmp_path, auth={'mode': 'authelia', 'admins': ['boss'],
                                       'users': [{'name': 'boss', 'groups': ['admins']}]})
    site = ant_stack.load_site(path)
    ant_stack.ensure_secrets(site)
    ant_stack.render(site, quiet=True)
    users_path = ant_stack.authelia_users_path(site)
    doc = yaml.safe_load(users_path.read_text())
    doc['users']['boss']['groups'] = ['admins', 'curators']             # changed on the page later
    users_path.write_text(yaml.safe_dump(doc))
    path = _write_site(tmp_path, auth={'mode': 'authelia', 'admins': ['boss'],
                                       'users': [{'name': 'boss', 'groups': ['admins']}, {'name': 'newbie'}]})
    site = ant_stack.load_site(path)
    ant_stack.ensure_secrets(site)
    ant_stack.render(site, quiet=True)
    users = yaml.safe_load(users_path.read_text())['users']
    assert users['boss']['groups'] == ['admins', 'curators'] and 'newbie' in users
