"""One definition per shared helper (GitLab #95).

The helpers that had drifted into copies now live once in ``lib/``: ``sql_quote.sql_str``,
``checksum.sha256_file``, ``auth_rules`` (admin rule, paper upload rule, internal secret) and
``de_labels`` (DE analysis level, technical terms); the page scripts call ``window.antEsc`` from
base.html, and the editors' markdown preview is rendered by ant-browse with the published page's code.

Two kinds of tests: the behaviour of each helper (the rule tables of #49 and #71 run through every
process that applies them), and guards that fail when a copy comes back.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import re
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import auth_rules
import checksum
import de_labels
import s3_etag
from sql_quote import sql_str

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVE_PATH = REPO_ROOT / 'bin' / 'api' / 'ant-serve'
MCP_PATH = REPO_ROOT / 'bin' / 'api' / 'ant-mcp'
TEMPLATES = REPO_ROOT / 'web' / 'templates'

_spec = importlib.util.spec_from_file_location('anthive_web_browser_shared_helpers', REPO_ROOT / 'web' / 'browser.py')
browser = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(browser)


def _python_sources():
    """Every Python file of the repo's code: lib, the bin tools (no extension), web."""
    for folder in ('lib', 'bin', 'web'):
        for path in sorted((REPO_ROOT / folder).rglob('*')):
            if not path.is_file() or '__pycache__' in path.parts:
                continue
            if path.suffix == '.py' or (path.suffix == '' and path.read_bytes()[:64].find(b'python') >= 0):
                yield path


def _defined_functions(path: Path):
    try:
        tree = ast.parse(path.read_text(encoding='utf-8'))
    except (SyntaxError, UnicodeDecodeError):
        return []
    return [node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]


@pytest.mark.parametrize('names, home', [
    ({'_sql_str', 'sql_str'}, 'lib/sql_quote.py'),
    ({'sha256_file', '_sha256_file'}, 'lib/checksum.py'),
    ({'de_method_level', '_de_method_level'}, 'lib/de_labels.py'),
])
def test_each_helper_is_defined_once(names, home):
    found = sorted(str(path.relative_to(REPO_ROOT)) for path in _python_sources()
                   if names & set(_defined_functions(path)))
    assert found == [home]


def test_no_process_keeps_its_own_admin_rule_or_secret_lookup():
    for path in (SERVE_PATH, MCP_PATH, REPO_ROOT / 'web' / 'browser.py'):
        source = path.read_text()
        assert "'admins' in groups" not in source and "user in auth['admins']" not in source, path
        assert "get_or_create_secret('internal_secret'" not in source, path
        assert "re.compile(r'(batch|interaction" not in source, path


# ── sql_str and sha256_file ─────────────────────────────────────────────────────

def test_sql_str_doubles_quotes_and_takes_any_value():
    assert sql_str("it's") == "'it''s'"
    assert sql_str("''") == "''''''"
    assert sql_str(3) == "'3'" and sql_str(Path('/a b')) == "'/a b'"


def test_sql_str_round_trips_through_duckdb():
    duckdb = pytest.importorskip('duckdb')
    hostile = "x'); DROP TABLE t; --"
    assert duckdb.connect().execute(f"SELECT {sql_str(hostile)}").fetchone()[0] == hostile


@pytest.mark.parametrize('size', [0, 1, (1 << 20) - 1, (1 << 20) + 3])
def test_sha256_file_matches_hashlib_for_any_chunk_size(tmp_path, size):
    data = bytes(range(256)) * (size // 256) + b'x' * (size % 256)
    path = tmp_path / 'f.bin'
    path.write_bytes(data)
    expected = hashlib.sha256(data).hexdigest()
    assert checksum.sha256_file(path) == expected
    assert checksum.sha256_file(path, chunk_size=7) == expected
    assert checksum.calculate_sha256(path) == expected
    assert s3_etag.sha256_file is checksum.sha256_file          # ant-sync and ingest_pipeline import it from there


# ── the admin rule, through every process that applies it ─────────────────────

ADMIN_CASES = [
    (None, set(), {'Remote-User': 'u', 'Remote-Groups': 'users, admins'}, True),
    (None, set(), {'Remote-User': 'u', 'Remote-Groups': 'Admins'}, True),          # case ignored
    (None, set(), {'Remote-User': 'u', 'Remote-Groups': 'users'}, False),
    (None, set(), {'Remote-User': 'u', 'Remote-Groups': 'sysadmins'}, False),      # whole names only
    ('authelia', {'u'}, {'Remote-User': 'u'}, False),                               # auth.admins only in basic
    ('basic', {'u'}, {'Remote-User': 'u'}, True),                                   # basic: no groups, a named admin
    ('basic', {'u'}, {'Remote-User': 'v'}, False),
    ('basic', {'u'}, {'Remote-User': 'u', 'Remote-Groups': 'users'}, False),        # groups sent: groups decide
    ('basic', {''}, {'Remote-Groups': ''}, False),                                  # no user, no admin
    ('none', set(), {'Remote-User': 'u', 'Remote-Groups': 'admins'}, False),        # no login, no identity
    (None, set(), {'X-Remote-User': 'u', 'X-Remote-Groups': 'admins'}, False),      # forgeable headers never read
    (None, set(), {}, False),
]


def _request(headers: Dict[str, str]) -> Request:
    return Request({'type': 'http', 'method': 'GET', 'path': '/', 'query_string': b'',
                    'headers': [(key.lower().encode(), value.encode()) for key, value in headers.items()]})


def _serve_functions(names, **namespace: Any) -> Dict[str, Any]:
    tree = ast.parse(SERVE_PATH.read_text())
    body = [node for node in tree.body if getattr(node, 'name', None) in names]
    namespace = {'Request': Request, 'HTTPException': HTTPException, 'Optional': Any, 'Tuple': Any, 'List': list,
                 **namespace}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SERVE_PATH), 'exec'), namespace)
    return namespace


@pytest.mark.parametrize('mode, admins, headers, expected', ADMIN_CASES)
def test_admin_rule_is_the_same_in_ant_serve_ant_browse_and_lib(monkeypatch, mode, admins, headers, expected):
    auth = {'mode': mode, 'admins': admins}
    assert auth_rules.headers_are_admin(_request(headers).headers, auth) is expected

    serve = _serve_functions({'_require_admin', '_caller_is_admin'}, get_auth_settings=lambda cfg=None: auth)
    assert serve['_caller_is_admin'](_request(headers)) is expected

    monkeypatch.setattr(browser, '_auth_settings_cfg', [auth])
    assert browser._is_admin(_request(headers)) is expected


@pytest.mark.parametrize('mode, admins, headers, expected', ADMIN_CASES)
def test_admin_rule_reaches_ant_mcp_through_the_verified_identity(mode, admins, headers, expected):
    """ant-serve's verify answer carries is_admin from _identity_is_admin; ant-mcp reads it (GitLab #49)."""
    auth = {'mode': mode, 'admins': admins}
    if 'Remote-User' not in headers:
        return                                    # an MCP link always has an owner
    raw_groups = headers.get('Remote-Groups', '')
    groups = [group for group in raw_groups.split(',') if group.strip()]
    serve = _serve_functions({'_identity_is_admin'}, get_auth_settings=lambda cfg=None: auth)
    verdict = serve['_identity_is_admin'](headers['Remote-User'], groups)
    assert verdict is auth_rules.identity_is_admin(headers['Remote-User'], groups, auth)
    if raw_groups.strip() or mode == 'none':
        assert verdict is expected
    tree = ast.parse(MCP_PATH.read_text())
    namespace: Dict[str, Any] = {'Optional': Any}
    exec(compile(ast.Module(body=[n for n in tree.body if getattr(n, 'name', None) == '_is_admin'], type_ignores=[]),
                 str(MCP_PATH), 'exec'), namespace)
    identity = {'user': headers['Remote-User'], 'groups': groups if mode != 'basic' else [], 'is_admin': verdict}
    assert namespace['_is_admin'](identity) is (verdict or 'admins' in {g.strip().lower() for g in identity['groups']})


UPLOAD_CASES = [
    (None, set(), ['admins', 'curators'], {'Remote-User': 'a', 'Remote-Groups': 'curators'}, True),
    (None, set(), ['admins', 'curators'], {'Remote-User': 'r', 'Remote-Groups': 'admins'}, True),
    (None, set(), ['admins', 'curators'], {'Remote-User': 'u', 'Remote-Groups': 'users'}, False),
    (None, set(), ['curators'], {'Remote-User': 'r', 'Remote-Groups': 'admins'}, False),   # admins not allowed
    ('basic', {'r'}, ['admins'], {'Remote-User': 'r'}, True),                            # basic admin by name
    ('basic', {'r'}, ['curators'], {'Remote-User': 'r'}, False),
    ('none', set(), ['admins', 'curators'], {'Remote-User': 'a', 'Remote-Groups': 'curators'}, False),
    (None, set(), ['curators'], {'Remote-Groups': 'curators'}, False),                   # no user
]


@pytest.mark.parametrize('mode, admins, allowed, headers, expected', UPLOAD_CASES)
def test_paper_upload_rule_is_the_same_in_ant_serve_ant_browse_and_lib(mode, admins, allowed, headers, expected):
    auth = {'mode': mode, 'admins': admins}
    assert auth_rules.headers_may_upload(_request(headers).headers, allowed, auth) is expected
    settings = {'mode': mode, 'admins': admins, 'upload_groups': allowed}
    assert browser._may_upload_papers(_request(headers), settings) is expected

    import config  # noqa: PLC0415
    serve = _serve_functions({'_require_uploader', '_require_admin', '_caller_is_admin'},
                             get_auth_settings=lambda cfg=None: auth, get_config=lambda: {}, JSONResponse=dict)
    original = config.get_library_upload_settings
    try:
        config.get_library_upload_settings = lambda cfg: {'upload_groups': allowed}
        user, refusal = serve['_require_uploader'](_request(headers))
    finally:
        config.get_library_upload_settings = original
    assert (refusal is None) is expected and (user == headers.get('Remote-User') if expected else user is None)


def test_internal_secret_precedence_is_config_then_env_then_file(tmp_path, monkeypatch):
    monkeypatch.setenv('ANTHIVE_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setenv('ANTHIVE_INTERNAL_SECRET', 'from-env')
    assert auth_rules.internal_secret({'internal_secret': 'from-config'}) == 'from-config'
    assert auth_rules.internal_secret({}) == 'from-env'
    monkeypatch.delenv('ANTHIVE_INTERNAL_SECRET')
    created = auth_rules.internal_secret({})
    assert len(created) > 40 and auth_rules.internal_secret({}) == created
    assert (tmp_path / 'state' / 'secrets' / 'internal_secret').read_text().strip() == created


# ── DE labels ───────────────────────────────────────────────────────────────────

def test_de_labels_rule_is_what_ant_mcp_and_the_web_ui_use():
    level = de_labels.de_method_level
    assert level('deseq2_pseudobulk') == level('limma-voom') == 'donor or sample (pseudobulk)'
    assert level('MAST') == level('wilcoxon') == 'cell' and level('') == level(None) == level('other') == ''
    assert browser.de_method_level is level and browser.DE_TECHNICAL_TERM is de_labels.DE_TECHNICAL_TERM
    assert de_labels.DE_TECHNICAL_TERM.search('batch2') and de_labels.DE_TECHNICAL_TERM.search('a:b')
    assert not de_labels.DE_TECHNICAL_TERM.search('genotype')


# ── window.antEsc ───────────────────────────────────────────────────────────────

_ESCAPE_TABLE = re.compile(r"""['"]&['"]\s*:\s*['"]&amp;['"]|replace\(/&/g""")


def test_only_base_html_defines_the_html_escape():
    holders = sorted(path.name for path in TEMPLATES.glob('*.html') if _ESCAPE_TABLE.search(path.read_text()))
    assert holders == ['base.html']
    base = (TEMPLATES / 'base.html').read_text()
    assert base.index('<script id="ant-esc">') < base.index('{{ effect_bar_assets() }}')   # before any page script


def test_ant_esc_escapes_markup_and_quotes():
    node = pytest.importorskip('shutil').which('node')
    if node is None:
        pytest.skip('node is not installed')
    import json
    import subprocess
    script = re.search(r'<script id="ant-esc">(.*?)</script>', (TEMPLATES / 'base.html').read_text(), re.S).group(1)
    hostile = ['<img src=x onerror="a">', "it's & more", None, 0]
    done = subprocess.run([node, '-e', 'var window = {};' + script
                           + f'console.log(JSON.stringify({json.dumps(hostile)}.map(window.antEsc)));'],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == ['&lt;img src=x onerror=&quot;a&quot;&gt;', 'it&#39;s &amp; more', '', '0']


# ── the editors' markdown preview ───────────────────────────────────────────────

@pytest.fixture
def web_client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.state.api_url = 'http://testapi'
    app.include_router(browser.router)
    monkeypatch.setattr(browser, '_auth_settings_cfg', [{'mode': None, 'admins': set()}])
    return TestClient(app)


ADMIN = {'Remote-User': 'root', 'Remote-Groups': 'admins'}
BODY = ('# Title\n\nSome **bold** and <script>alert(1)</script> text with a [link](https://example.org) and '
        '[bad](javascript:alert(1)).\n\n![violin](plot:violin?x=ant_sex&y=APOE)\n\n- one\n- two\n')


def test_markdown_preview_equals_the_published_rendering(web_client):
    answer = web_client.post('/admin/markdown-preview', json={'markdown': BODY, 'db_id': 'GroupA/ds1'}, headers=ADMIN)
    assert answer.status_code == 200 and answer.headers['cache-control'] == 'no-store'
    expected = browser._expand_plot_thumbnails(browser._store_markdown(BODY), default_db='GroupA/ds1')
    html = answer.json()['html']
    assert html == expected
    assert '<script>' not in html and 'href="javascript' not in html and '<strong>bold</strong>' in html
    assert '/browse/GroupA/ds1/plot/violin' in html                       # the thumbnail, as on the dataset page
    collection = web_client.post('/admin/markdown-preview', json={'markdown': BODY}, headers=ADMIN).json()['html']
    assert collection == browser._expand_plot_thumbnails(browser._store_markdown(BODY), default_db=None)


def test_markdown_preview_is_for_admins_and_checks_its_input(web_client):
    assert web_client.post('/admin/markdown-preview', json={'markdown': 'x'},
                           headers={'Remote-User': 'u', 'Remote-Groups': 'users'}).status_code == 403
    assert web_client.post('/admin/markdown-preview', json={'markdown': 'x'}).status_code == 403
    assert web_client.post('/admin/markdown-preview', json={'markdown': 5}, headers=ADMIN).status_code == 400
    big = 'x' * (browser.MARKDOWN_PREVIEW_MAX_CHARS + 1)
    assert web_client.post('/admin/markdown-preview', json={'markdown': big}, headers=ADMIN).status_code == 413


def test_editors_use_the_server_preview():
    for name in ('edit_collection.html', 'edit_dataset.html'):
        text = (TEMPLATES / name).read_text()
        assert 'function md(' not in text and 'function inline(' not in text, name
        assert '{{ markdown_preview_js() }}' in text and 'window.antMarkdownPreview(body.value' in text, name
