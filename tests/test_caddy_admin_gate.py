"""The Caddy admin-API gate matches the admins group as a whole list element (GitLab #80).

``Remote-Groups`` is a comma-separated list. The gate used a glob
(``*admins*``), so a group such as ``sysadmins`` passed it. The test reads
the regexp from config/Caddyfile and checks it against header values; RE2
(Caddy) and Python ``re`` agree on this pattern. When caddy is installed it
also checks that the Caddyfile still adapts.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
CADDYFILE = REPO / 'config' / 'Caddyfile'


def _gate_pattern() -> str:
    text = CADDYFILE.read_text()
    block = text[text.index('@anthive_admin_api_forbidden {'):]
    block = block[:block.index('}')]
    match = re.search(r'not header_regexp Remote-Groups (\S+)', block)
    assert match, block
    return match.group(1)


@pytest.mark.parametrize('header,passes', [
    ('admins', True),
    ('users,admins', True),
    ('users, admins', True),
    ('admins,curators', True),
    ('x,admins ,y', True),
    ('sysadmins', False),
    ('admins-old', False),
    ('users,notadmins', False),
    ('', False),
])
def test_admin_gate_matches_whole_group(header, passes):
    assert bool(re.search(_gate_pattern(), header)) is passes


def test_no_substring_glob_left():
    assert 'Remote-Groups *admins*' not in CADDYFILE.read_text()


@pytest.mark.skipif(shutil.which('caddy') is None, reason='caddy not installed')
def test_caddyfile_adapts():
    env = dict(os.environ, ANTHIVE_AUTH_SNIPPET='caddy-auth.none')
    result = subprocess.run(['caddy', 'adapt', '--config', 'Caddyfile'], cwd=CADDYFILE.parent,
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert '"header_regexp"' in result.stdout
