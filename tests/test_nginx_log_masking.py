"""Every nginx access log in config/ masks personal MCP link tokens (GitLab #79).

A personal MCP link is ``/mcp/u/amcp_<token>``; the token is a credential.
nginx's default ``combined`` format writes the full URI, so every
``access_log`` line in the shipped nginx configs must name the
``anthive_masked`` format, and every file that uses it must define it (the
vhost examples are dropped into conf.d on their own).
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NGINX_FILES = [
    REPO / 'config' / 'nginx.conf',
    REPO / 'config' / 'examples' / 'nginx-vhost.authelia.conf.example',
    REPO / 'config' / 'examples' / 'nginx-vhost.public.conf.example',
]


def _directives(path: Path, name: str) -> list[str]:
    lines = []
    for raw in path.read_text().splitlines():
        line = raw.split('#', 1)[0].strip()
        if line.startswith(name + ' '):
            lines.append(line)
    return lines


def test_every_access_log_uses_the_masked_format():
    for path in NGINX_FILES:
        access_logs = _directives(path, 'access_log')
        assert access_logs, path
        for line in access_logs:
            assert line.rstrip(';').split()[-1] == 'anthive_masked', (path, line)


def test_masked_format_is_defined_and_masks_mcp_tokens():
    for path in NGINX_FILES:
        text = path.read_text()
        assert 'log_format anthive_masked' in text, path
        assert '$anthive_log_uri' in text, path
        assert re.search(r'amcp_REDACTED', text), path
        # the request line must not fall back to the raw URI
        fmt = text[text.index('log_format anthive_masked'):]
        fmt = fmt[:fmt.index(';')]
        assert '$request_uri' not in fmt and '"$request"' not in fmt, path


def test_every_server_block_logs_explicitly():
    """A server without access_log falls back to the default combined log."""
    for path in NGINX_FILES:
        text = path.read_text()
        blocks = re.split(r'^\s*server\s*\{', text, flags=re.M)[1:]
        assert blocks, path
        for block in blocks:
            # cut at the next top-level server (split already did) ; a block
            # here may contain nested locations, which inherit the server log
            assert 'access_log' in block, (path, block[:120])
