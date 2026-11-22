"""The Authelia SMTP password reaches the container stack (GitLab #37).

Only ant-supervisor set AUTHELIA_NOTIFIER_SMTP_PASSWORD_FILE; the compose
stack never did, so password-reset mail failed to log in. ant-stack now
sets it on the authelia service when `auth.smtp` has a username, and
`check` refuses a missing or empty password file. Without a username (or
without smtp) the variable stays unset: on its own it makes Authelia see an
smtp notifier next to the filesystem one, which is a config error.
"""
from __future__ import annotations

import os

import yaml

from tests.test_ant_stack_artefacts import _write_site, ant_stack  # noqa: F401

SMTP = {'address': 'submission://smtp.example.org:587', 'username': 'no-reply@example.org',
        'sender': 'Anthive <no-reply@example.org>'}


def _load(ant_stack, tmp_path, smtp):
    tmp_path.mkdir(parents=True, exist_ok=True)
    auth = {'mode': 'authelia', 'admins': ['boss'], 'users': [{'name': 'boss', 'groups': ['admins']}],
            'smtp': smtp}
    site = ant_stack.load_site(_write_site(tmp_path, auth=auth))
    ant_stack.ensure_secrets(site)
    return site


def _authelia_env(ant_stack, site) -> dict:
    return ant_stack.render_compose_site(site)['services']['authelia'].get('environment') or {}


def _smtp_problems(ant_stack, site) -> list[str]:
    return [p for p in ant_stack.check(site, running=True) if 'secrets/smtp' in p]


def test_smtp_with_username_sets_the_password_file(tmp_path, ant_stack):
    site = _load(ant_stack, tmp_path, SMTP)
    assert _authelia_env(ant_stack, site) == {'AUTHELIA_NOTIFIER_SMTP_PASSWORD_FILE': '/config/secrets/smtp'}
    rendered = yaml.safe_load(ant_stack.render_authelia(site))
    assert rendered['notifier']['smtp']['username'] == 'no-reply@example.org'
    assert 'password' not in rendered['notifier']['smtp']        # never written into the config file


def test_check_refuses_a_missing_or_empty_password(tmp_path, ant_stack):
    site = _load(ant_stack, tmp_path, SMTP)
    problems = _smtp_problems(ant_stack, site)
    assert len(problems) == 1 and 'authelia/secrets/smtp is missing or empty' in problems[0]
    secret = site['_state'] / 'authelia' / 'secrets' / 'smtp'
    secret.write_text('\n')
    assert len(_smtp_problems(ant_stack, site)) == 1
    secret.write_text('s3cret\n')
    os.chmod(secret, 0o600)
    assert _smtp_problems(ant_stack, site) == []


def test_no_smtp_or_no_username_leaves_it_unset(tmp_path, ant_stack):
    site = _load(ant_stack, tmp_path, None)
    assert _authelia_env(ant_stack, site) == {}
    assert _smtp_problems(ant_stack, site) == []
    relay = {key: value for key, value in SMTP.items() if key != 'username'}
    site = _load(ant_stack, tmp_path / 'relay', relay)
    assert _authelia_env(ant_stack, site) == {}
    assert _smtp_problems(ant_stack, site) == []

