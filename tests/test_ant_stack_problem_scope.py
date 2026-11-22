"""`ant-stack up` / `init` skip only the missing ingest image, by scope, not by the word "ingest" (GitLab #35).

They used to drop every problem whose text contained "ingest", which hid
real ones such as a central-watcher site without its ingestion key pair.
`check` now tags the missing ingest image as a `Problem` with scope
`ingest_image`; `blocking_for_up` drops only that scope.
"""
from __future__ import annotations

import argparse
import subprocess

from tests.test_ant_stack_2472 import _central_site
from tests.test_ant_stack_artefacts import S3_ON, _site, ant_stack  # noqa: F401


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
