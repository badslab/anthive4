"""`ant-stack up` / `init` skip only the missing ingest image, by scope, not by the word "ingest" (GitLab #35).

They used to drop every problem whose text contained "ingest", which hid
real ones such as a central-watcher site without its ingestion key pair.
`check` now tags the missing ingest image as a `Problem` with scope
`ingest_image`; `blocking_for_up` drops only that scope.
"""
from __future__ import annotations

import argparse
import ast
import subprocess
from pathlib import Path

import pytest

from tests.test_ant_stack_2472 import _central_site
from tests.test_ant_stack_artefacts import S3_ON, _site, _write_site, ant_stack  # noqa: F401


def _fake_docker(monkeypatch, ant_stack, missing_images=('ingest',)):
    """docker is there; `image inspect` fails for the images whose ref contains one of ``missing_images``."""
    monkeypatch.setattr(ant_stack.shutil, 'which', lambda name, **kwargs: '/usr/bin/' + name)
    monkeypatch.setattr(ant_stack, 'image_space_warning', lambda site, only_missing=False: None)
    monkeypatch.setattr(ant_stack, '_site_is_up', lambda site: True)

    def fake_run(command, **kwargs):
        if command[:2] == ['docker', 'compose']:
            return subprocess.CompletedProcess(command, 0, stdout='2.29\n', stderr='')
        if command[:3] == ['docker', 'image', 'inspect']:
            missing = any(name in command[3] for name in missing_images)
            return subprocess.CompletedProcess(command, 1 if missing else 0, stdout='', stderr='')
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')

    monkeypatch.setattr(ant_stack.subprocess, 'run', fake_run)


def test_problem_is_a_str_with_id_and_scope(ant_stack):
    problem = ant_stack.Problem('image x not present', id='image_missing_ingest', scope='ingest_image')
    assert problem == 'image x not present' and isinstance(problem, str)
    assert problem.id == 'image_missing_ingest' and problem.scope == 'ingest_image'
    assert ant_stack.problem_scope('a plain string') == 'site'


def test_blocking_for_up_keeps_problems_that_mention_ingest(ant_stack):
    problems = [
        ant_stack.Problem('image reg/anthive-ingest:1 not present locally', id='image_missing_ingest',
                          scope='ingest_image'),
        'datasets.central_watcher is set but secrets/s3_ingest_access_key_id are missing',
        'datasets.central_watcher.watcher_public_keys is empty: the site cannot check the ingest results',
    ]
    assert ant_stack.blocking_for_up(problems) == problems[1:]


def test_missing_ingest_image_is_tagged_and_app_image_is_not(tmp_path, ant_stack, monkeypatch):
    site = _site(ant_stack, tmp_path, s3=S3_ON)
    _fake_docker(monkeypatch, ant_stack, missing_images=('anthive-ingest', 'anthive-app'))
    problems = ant_stack.check(site, running=True)
    images = {getattr(p, 'id', None): p for p in problems if str(p).startswith('image ')}
    assert images['image_missing_ingest'].scope == 'ingest_image'
    assert images['image_missing_app'].scope == 'site'
    blocking = ant_stack.blocking_for_up(problems)
    assert images['image_missing_app'] in blocking and images['image_missing_ingest'] not in blocking


def test_central_site_without_ingestion_keys_blocks_up(tmp_path, ant_stack, monkeypatch, capsys):
    site = _central_site(ant_stack, tmp_path, ingest_pair=False, services={'dataset_deposit': True})
    _fake_docker(monkeypatch, ant_stack, missing_images=('anthive-ingest',))
    problems = ant_stack.check(site, running=True)
    blocking = ant_stack.blocking_for_up(problems)
    assert any('s3_ingest_access_key_id' in problem for problem in blocking)
    assert not any(getattr(problem, 'scope', 'site') == 'ingest_image' for problem in blocking)

    composed = []
    monkeypatch.setattr(ant_stack, 'run_compose', lambda *args, **kwargs: composed.append(args) or 0)
    result = ant_stack.cmd_up(argparse.Namespace(site=str(tmp_path / 'site.yaml'), no_wait=True,
                                                 wait_timeout=10))
    assert result == 1
    assert composed == []                                    # nothing started
    assert 's3_ingest_access_key_id' in capsys.readouterr().out


# ── GitLab #93: every problem carries a stable id ─────────────────────────

ANT_STACK_SOURCE = (Path(__file__).resolve().parent.parent / 'bin' / 'ops' / 'ant-stack').read_text()


def test_every_problem_append_in_the_source_is_a_problem_with_an_id():
    """No `problems.append("text")` is left: each is `Problem(text, id=...)` with a literal (or f-string) id."""
    tree = ast.parse(ANT_STACK_SOURCE)
    plain = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'append'
                and isinstance(node.func.value, ast.Name) and node.func.value.id == 'problems'):
            argument = node.args[0]
            if not (isinstance(argument, ast.Call) and getattr(argument.func, 'id', '') == 'Problem'):
                plain.append(node.lineno)
    assert not plain, f"problems.append without Problem(...) at lines {plain}"
    calls = [node for node in ast.walk(tree)
             if isinstance(node, ast.Call) and getattr(node.func, 'id', '') == 'Problem']
    assert len(calls) >= 45
    for call in calls:
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        assert 'id' in keywords, f"Problem(...) without id at line {call.lineno}"
        assert isinstance(keywords['id'], (ast.Constant, ast.JoinedStr)), call.lineno


def test_problem_needs_a_well_formed_id(ant_stack):
    with pytest.raises(TypeError):
        ant_stack.Problem('no id')
    with pytest.raises(ValueError):
        ant_stack.Problem('bad id', id='Not An Id')


def _broken_site_yaml(tmp_path):
    return _write_site(
        tmp_path,
        site={'name': 'unit', 'public_url': 'https://localhost'},
        data={'h5adstore': str(tmp_path / 'no-store'), 'genesetstore': str(tmp_path / 'no-genesets'),
              'extra_mounts': [str(tmp_path / 'no-mount')]},
        scratch_dir=str(tmp_path / 'no-scratch'),
        services={'dataset_deposit': True},
        artefacts={'enabled': True},
        auth={'mode': 'authelia', 'admins': ['boss'], 'mdoe': 'typo'},
    )


def test_check_returns_only_problems_with_ids_and_up_blocks_by_scope(tmp_path, ant_stack, monkeypatch):
    site = ant_stack.load_site(_broken_site_yaml(tmp_path))
    _fake_docker(monkeypatch, ant_stack, missing_images=('anthive-ingest',))
    problems = ant_stack.check(site, running=True)
    assert len(problems) >= 10
    plain = [str(problem) for problem in problems if not isinstance(problem, ant_stack.Problem)]
    assert not plain, plain
    ids = {problem.id for problem in problems}
    assert {'site_key_unknown', 'data_path_not_a_directory', 'state_dir_missing', 'deposits_need_s3',
            'artefacts_need_s3', 'extra_mount_missing', 'scratch_dir_missing', 'public_url_host_refused',
            'image_missing_ingest'} <= ids, ids
    assert all(ant_stack.PROBLEM_ID_RE.fullmatch(problem.id) for problem in problems)
    # up drops exactly the ingest image problem, by its scope
    assert [p.id for p in problems if p not in ant_stack.blocking_for_up(problems)] == ['image_missing_ingest']


def test_check_without_docker_and_the_user_admin_rule_have_ids(tmp_path, ant_stack, monkeypatch):
    site = _site(ant_stack, tmp_path)
    monkeypatch.setattr(ant_stack.shutil, 'which', lambda name, **kwargs: None)
    monkeypatch.setattr(ant_stack.subprocess, 'run',
                        lambda command, **kwargs: subprocess.CompletedProcess(command, 1, stdout='', stderr=''))
    problems = ant_stack.check(site, running=True)
    assert 'docker_missing' in {getattr(problem, 'id', None) for problem in problems}
    assert all(isinstance(problem, ant_stack.Problem) for problem in problems), problems
    finding, = ant_stack.user_admin_rule_findings(site, None)
    assert finding.id == 'authelia_config_missing' and finding.scope == 'site'
