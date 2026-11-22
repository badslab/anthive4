"""ant-build-reports reads the config through lib/config and writes to configured dirs (GitLab #41).

Since the bin/<domain>/ reorg it looked for bin/anthive.yaml and crashed. It
now loads the config with lib/config (so ANTHIVE_CONFIG works), caches the
repos under tmp_dir and writes the sites under webapp_dir/report, never
under the repo. The test builds a static report from a local git repo.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / 'bin' / 'ops' / 'ant-build-reports'


def _git(*args, cwd):
    subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True,
                   env=dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.org',
                            GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.org'))


def test_static_report_goes_to_configured_dirs(tmp_path):
    source = tmp_path / 'source'
    (source / 'site').mkdir(parents=True)
    (source / 'site' / 'index.html').write_text('<p>report</p>')
    _git('init', '-q', cwd=source)
    _git('add', '.', cwd=source)
    _git('commit', '-q', '-m', 'init', cwd=source)

    config_path = tmp_path / 'anthive.yaml'
    config_path.write_text(
        'reports:\n'
        f'  - name: Test\n    repo: {source.as_uri()}\n    slug: test-report\n'
        '    build: static\n    folder: site\n')
    env = dict(os.environ, ANTHIVE_CONFIG=str(config_path),
               ANTHIVE_TMP_DIR=str(tmp_path / 'tmp'), ANTHIVE_WEBAPP_DIR=str(tmp_path / 'webapp'))
    result = subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / 'webapp' / 'report' / 'test-report' / 'index.html').read_text() == '<p>report</p>'
    assert (tmp_path / 'tmp' / 'report-repos' / 'test-report' / '.git').is_dir()


def test_broken_config_is_an_error(tmp_path):
    config_path = tmp_path / 'anthive.yaml'
    config_path.write_text('auth: 5\n')
    env = dict(os.environ, ANTHIVE_CONFIG=str(config_path), ANTHIVE_TMP_DIR=str(tmp_path / 'tmp'))
    result = subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 2, result.stdout + result.stderr
    assert 'cannot load the anthive config' in result.stderr
