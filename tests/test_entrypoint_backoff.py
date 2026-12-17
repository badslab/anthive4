"""docker/entrypoint.sh: a fatal start error in a service role backs off before exiting (GitLab #99).

compose restarts api/web/mcp (``restart: unless-stopped``), so a missing
mount or config turned into a fast restart loop, although the entrypoint
said it must not. The service roles now print the FATAL line, wait
``ANTHIVE_FATAL_BACKOFF`` seconds and exit 64; one-off commands exit at once.
Runs the script outside the image with ``ANTHIVE_HOME_DIR`` pointing at the
checkout. It creates ``/tmp/anthive-links`` like it does in the image.
"""

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ENTRYPOINT = REPO / 'docker' / 'entrypoint.sh'

pytestmark = pytest.mark.skipif(shutil.which('bash') is None, reason='bash not installed')


def _run(tmp_path, *args, **env_extra):
    env = {
        'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
        'ANTHIVE_HOME_DIR': str(REPO),
        'MPLCONFIGDIR': str(tmp_path / 'mpl'),
        'NUMBA_CACHE_DIR': str(tmp_path / 'numba'),
        **env_extra,
    }
    started = time.monotonic()
    result = subprocess.run(['bash', str(ENTRYPOINT), *args], env=env, capture_output=True,
                            text=True, timeout=60)
    return result, time.monotonic() - started


def test_service_role_waits_before_exiting(tmp_path):
    result, elapsed = _run(tmp_path, 'api', ANTHIVE_FATAL_BACKOFF='2')
    assert result.returncode == 64, result.stderr
    assert 'FATAL: ANTHIVE_CONFIG is not set' in result.stderr
    assert 'waiting 2s' in result.stderr
    assert elapsed >= 2


def test_missing_store_in_service_role_also_backs_off(tmp_path):
    config = tmp_path / 'anthive.yaml'
    config.write_text('{}\n')
    result, elapsed = _run(tmp_path, 'api', ANTHIVE_FATAL_BACKOFF='1', ANTHIVE_CONFIG=str(config),
                           ANTHIVE_H5ADSTORE=str(tmp_path / 'missing'))
    assert result.returncode == 64
    assert 'missing bind mount' in result.stderr
    assert elapsed >= 1


def test_backoff_zero_exits_at_once(tmp_path):
    result, elapsed = _run(tmp_path, 'web', ANTHIVE_FATAL_BACKOFF='0')
    assert result.returncode == 64
    assert 'waiting' not in result.stderr
    assert elapsed < 5


def test_one_off_command_does_not_wait(tmp_path):
    result, elapsed = _run(tmp_path, 'true', ANTHIVE_FATAL_BACKOFF='30',
                           ANTHIVE_CONFIG=str(tmp_path / 'absent.yaml'))
    assert result.returncode == 64
    assert 'waiting' not in result.stderr
    assert elapsed < 5


def test_accounts_role_needs_its_config_and_backs_off(tmp_path):
    result, elapsed = _run(tmp_path, 'accounts', ANTHIVE_FATAL_BACKOFF='1')
    assert result.returncode == 64
    assert 'FATAL: ANTHIVE_CONFIG is not set' in result.stderr and 'waiting 1s' in result.stderr
    assert elapsed >= 1
    assert 'exec python bin/api/ant-accounts --host 0.0.0.0 --port 8095' in ENTRYPOINT.read_text()
