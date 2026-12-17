"""Every nginx access log in config/ masks personal MCP link tokens (GitLab #79).

A personal MCP link is ``/mcp/u/amcp_<token>``; the token is a credential.
nginx's default ``combined`` format writes the full URI, so every
``access_log`` line in the shipped nginx configs must name the
``anthive_masked`` format, and every file that uses it must define it (the
vhost examples are dropped into conf.d on their own).
"""

import re

import pytest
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


def _masked_uri(path: Path, request_uri: str) -> str:
    """Apply the file's two map blocks to ``request_uri`` the way nginx would (PCRE named groups as Python's)."""
    variables = {'request_uri': request_uri}
    text = path.read_text()
    for source, target in (('request_uri', 'anthive_log_uri_once'), ('anthive_log_uri_once', 'anthive_log_uri')):
        block = re.search(r'map \$' + source + r' \$' + target + r' \{\n(.*?)\n\s*\}', text, re.S).group(1)
        regex, value = re.search(r'"~\*(.*?)"\s+"(.*?)";', block).groups()
        match = re.match(regex.replace('(?<', '(?P<'), variables[source], re.I)
        if match:
            variables[target] = re.sub(r'\$\{(\w+)\}', lambda ref, groups=match.groupdict(): groups[ref.group(1)],
                                       value)
        else:
            variables[target] = variables[source]
    return variables['anthive_log_uri']


TOKEN = 'amcp_Ab3_x-9Zq_Q2w'


@pytest.mark.parametrize('uri, expected', [
    (f'/mcp/u/{TOKEN}', '/mcp/u/amcp_REDACTED'),
    (f'/mcp/u/{TOKEN}/messages?x=1', '/mcp/u/amcp_REDACTED/messages?x=1'),
    (f'/mcp?token={TOKEN}&a=b', '/mcp?token=amcp_REDACTED&a=b'),
    (f'/x/AMCP_{TOKEN[5:]}', '/x/amcp_REDACTED'),
    (f'/x/amcp%5F{TOKEN[5:]}?y', '/x/amcp_REDACTED?y'),
    (f'/a/{TOKEN}?b={TOKEN}', '/a/amcp_REDACTED?b=amcp_REDACTED'),
    ('/api/databases?q=amcp', '/api/databases?q=amcp'),
    ('/api/genes/TREM2', '/api/genes/TREM2'),
])
@pytest.mark.parametrize('path', NGINX_FILES, ids=lambda path: path.name)
def test_tokens_are_masked_anywhere_in_the_uri(path, uri, expected):
    """GitLab #79: the first fix masked only a /mcp/u/ prefix; a token in the query or elsewhere was logged."""
    masked = _masked_uri(path, uri)
    assert masked == expected
    assert TOKEN[5:] not in masked
