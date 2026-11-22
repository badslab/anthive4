"""ant-supervisor refuses a broken config instead of starting on defaults (GitLab #42).

It used to catch every exception from ``load_config`` and fall back to
built-in defaults (``./data/h5adstore``, default ports, MCP on). Now it is
lenient about unknown top-level keys, like the servers it starts, and stops
with exit code 2 on any other config error. ``status`` is used as the probe:
it only reads the state file under ``tmp_dir``.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SUPERVISOR = REPO / 'bin' / 'ops' / 'ant-supervisor'


def _run(tmp_path: Path, config_text: str) -> subprocess.CompletedProcess:
    config_path = tmp_path / 'anthive.yaml'
    config_path.write_text(config_text)
    env = dict(os.environ, ANTHIVE_CONFIG=str(config_path), ANTHIVE_TMP_DIR=str(tmp_path / 'tmp'))
    env.pop('ANTHIVE_CONFIG_STRICT', None)
    return subprocess.run([sys.executable, str(SUPERVISOR), 'status'], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=60)


def test_broken_config_stops_the_supervisor(tmp_path):
    result = _run(tmp_path, 'auth: 5\n')
    assert result.returncode == 2, result.stdout + result.stderr
    assert 'cannot load the anthive config' in result.stderr


def test_bad_ui_value_stops_the_supervisor(tmp_path):
    result = _run(tmp_path, 'ui:\n  mcp: maybe\n')
    assert result.returncode == 2, result.stdout + result.stderr


def test_unknown_top_level_key_is_only_a_warning(tmp_path):
    result = _run(tmp_path, 'a_key_from_a_newer_release: 1\n')
    # status exits 1 when no supervisor runs; what matters is that it got that far
    assert result.returncode == 1, result.stdout + result.stderr
    assert 'No supervisor state file' in result.stdout


def test_good_config_reaches_status(tmp_path):
    result = _run(tmp_path, 'rest_api_port: 18080\n')
    assert result.returncode == 1, result.stdout + result.stderr
