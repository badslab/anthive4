"""/groups/{id} parses each .md once per version (GitLab #50)."""
import ast
import collections
import copy
import os
from pathlib import Path
from threading import Lock
from typing import Any, Dict, Tuple

SERVE_PATH = Path(__file__).resolve().parent.parent / 'bin' / 'api' / 'ant-serve'


def _load(parse):
    tree = ast.parse(SERVE_PATH.read_text())
    wanted = {'_MD_PARSE_CACHE', '_MD_PARSE_LOCK', '_MD_PARSE_MAX', '_parse_md_cached'}
    body = []
    for node in tree.body:
        name = getattr(node, 'name', None)
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            name = next((t.id for t in targets if isinstance(t, ast.Name)), None)
        if name in wanted:
            body.append(node)
    namespace = {'collections': collections, 'copy': copy, 'Lock': Lock, 'Path': Path, 'Dict': Dict, 'Any': Any,
                 'Tuple': Tuple, 'parse_md_file': parse}
    exec(compile(ast.Module(body=body, type_ignores=[]), str(SERVE_PATH), 'exec'), namespace)
    return namespace['_parse_md_cached']


def test_a_md_is_parsed_once_per_version_and_callers_get_copies(tmp_path):
    calls = []

    def parse(path):
        calls.append(path)
        return {'group_id': path.read_text().strip()}, 'body'

    cached = _load(parse)
    md = tmp_path / 'a.md'
    md.write_text('S25')
    assert cached(md)[0] == {'group_id': 'S25'}
    cached(md)[0]['group_id'] = 'changed'
    assert cached(md)[0] == {'group_id': 'S25'} and len(calls) == 1
    md.write_text('S26 ')
    os.utime(md, ns=(1, 1))
    assert cached(md)[0] == {'group_id': 'S26'} and len(calls) == 2


def test_the_groups_route_uses_the_cache():
    source = SERVE_PATH.read_text()
    start = source.index('def get_group_info(')
    route = source[start:source.index('\n@app.', start)]
    assert 'parse_md_file(' not in route.replace('_parse_md_cached(', '')


def test_a_missing_md_reads_as_empty_and_nested_values_are_copied(tmp_path):
    """A dataset .md removed before the next rescan made every /groups/{id} request answer 500."""
    def parse(path):
        return {'caveats': [{'message': path.read_text()}]}, 'body'

    cached = _load(parse)
    assert cached(tmp_path / 'gone.md') == ({}, '')
    md = tmp_path / 'a.md'
    md.write_text('x')
    cached(md)[0]['caveats'][0]['message'] = 'changed'
    cached(md)[0]['caveats'].append({})
    assert cached(md)[0] == {'caveats': [{'message': 'x'}]}
    md.unlink()
    assert cached(md) == ({}, '')
