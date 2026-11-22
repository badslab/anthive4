"""`make test-ci` and GitLab CI run the image's software stack (GitLab #1, #107).

The image (docker/Dockerfile) installs docker/requirements-app.lock into Python 3.11 with a pinned uv.
`make test-ci` must install the same lock on the same Python, and .gitlab-ci.yml must use the same base
image and uv version, or the CI result says nothing about what the containers run.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent


def _dockerfile_args() -> dict:
    text = (REPO / 'docker' / 'Dockerfile').read_text()
    return dict(re.findall(r'^ARG (\w+)=(\S+)', text, re.M))


def _makefile_var(name: str) -> str:
    match = re.search(rf'^{name}\s*\??=\s*(.+)$', (REPO / 'Makefile').read_text(), re.M)
    assert match, f'{name} missing from the Makefile'
    return match.group(1).strip()


def _test_ci_recipe() -> str:
    text = (REPO / 'Makefile').read_text()
    match = re.search(r'^test-ci:\n((?:\t.*\n)+)', text, re.M)
    assert match, 'no test-ci target in the Makefile'
    return match.group(1)


def test_test_ci_installs_the_image_lock_on_the_image_python():
    recipe = _test_ci_recipe()
    assert '--with-requirements docker/requirements-app.lock' in recipe
    assert '--no-project' in recipe
    image_python = re.match(r'python:(\d+\.\d+)', _dockerfile_args()['PYTHON_IMAGE']).group(1)
    assert _makefile_var('TEST_CI_PYTHON') == image_python


def test_test_ci_extra_tools_are_pinned_and_not_in_the_lock():
    tools = re.findall(r"--with '([^']+)'", _makefile_var('TEST_CI_TOOLS'))
    assert tools, 'TEST_CI_TOOLS is empty'
    locked = {line.split('==')[0].lower() for line in
              (REPO / 'docker' / 'requirements-app.lock').read_text().splitlines()
              if '==' in line and not line.startswith((' ', '#'))}
    for tool in tools:
        name, _, version = tool.partition('==')
        assert version, f'{tool} is not pinned'
        # a test tool that is also in the lock would override the image's version
        assert name.lower() not in locked, f'{name} is in the lock; drop it from TEST_CI_TOOLS'


def test_gitlab_ci_matches_the_image():
    ci = yaml.safe_load((REPO / '.gitlab-ci.yml').read_text())
    args = _dockerfile_args()
    job = ci['test']
    assert job['image'] == args['PYTHON_IMAGE']
    assert job['variables']['UV_VERSION'] == args['UV_IMAGE'].rsplit(':', 1)[1]
    assert any('make test-ci' in line for line in job['script'])
    # no deploy, no registry login, no secrets in the CI file
    text = (REPO / '.gitlab-ci.yml').read_text()
    assert ci['stages'] == ['test']
    for word in ('docker login', 'CI_REGISTRY_PASSWORD', 'push-images', 'ant-stack'):
        assert word not in text
