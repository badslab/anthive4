"""ant_s3 reads S3 settings like `ant sync` and never shows or takes a secret on argv (GitLab #75).

- The config source is lib/config (ANTHIVE_CONFIG), not the first anthive.yaml
  found walking up from the current directory.
- The defaults' null values do not wipe settings from the environment.
- `show` prints no character of the secret key; `set secret-key VALUE` is
  refused, `set secret-key -` reads standard input.
"""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import io
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture()
def ant_s3(monkeypatch, tmp_path):
    pytest.importorskip('boto3')
    loader = importlib.machinery.SourceFileLoader('ant_s3_under_test', str(REPO / 'bin' / 'ops' / 'ant_s3'))
    spec = importlib.util.spec_from_loader('ant_s3_under_test', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    monkeypatch.setattr(module, 'CREDENTIALS_FILE', tmp_path / 'home' / '.anthive' / 'credentials.yaml')
    for name in ('ANT_S3_ENDPOINT', 'ANT_S3_REGION', 'ANT_S3_BUCKET', 'ANT_S3_PREFIX', 'ANT_S3_ACCESS_KEY',
                 'ANT_S3_SECRET_KEY'):
        monkeypatch.delenv(name, raising=False)
    return module


def _config(tmp_path: Path, monkeypatch, s3: dict | None) -> None:
    path = tmp_path / 'site-anthive.yaml'
    path.write_text(yaml.safe_dump({'s3': s3} if s3 is not None else {}))
    monkeypatch.setenv('ANTHIVE_CONFIG', str(path))


def test_the_configured_file_wins_over_one_in_the_working_directory(ant_s3, tmp_path, monkeypatch):
    _config(tmp_path, monkeypatch, {'bucket': 'sync-bucket', 'access_key_id': 'AK'})
    workdir = tmp_path / 'work'
    workdir.mkdir()
    (workdir / 'anthive.yaml').write_text(yaml.safe_dump({'s3': {'bucket': 'some-other-bucket'}}))
    monkeypatch.chdir(workdir)
    config = ant_s3.load_config()
    assert config['bucket'] == 'sync-bucket' and config['access_key_id'] == 'AK'


def test_default_nulls_do_not_wipe_environment_settings(ant_s3, tmp_path, monkeypatch):
    _config(tmp_path, monkeypatch, None)
    monkeypatch.setenv('ANT_S3_BUCKET', 'env-bucket')
    monkeypatch.setenv('ANT_S3_SECRET_KEY', 'env-secret')
    config = ant_s3.load_config()
    assert config['bucket'] == 'env-bucket' and config['secret_access_key'] == 'env-secret'


def test_show_prints_no_part_of_the_secret(ant_s3, tmp_path, monkeypatch, capsys):
    secret = 'wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY'
    ant_s3.cmd_show({'bucket': 'b', 'secret_access_key': secret}, None)
    out = capsys.readouterr().out
    assert '(set, hidden)' in out
    assert secret[:4] not in out and secret[-4:] not in out


def test_set_secret_key_refuses_argv_and_reads_stdin(ant_s3, monkeypatch, capsys):
    with pytest.raises(SystemExit) as exc:
        ant_s3.cmd_set({}, argparse.Namespace(key='secret-key', value='wJalrXUtn'))
    assert exc.value.code == 2
    assert not ant_s3.CREDENTIALS_FILE.exists()

    monkeypatch.setattr('sys.stdin', io.StringIO('piped-secret\n'))
    ant_s3.cmd_set({}, argparse.Namespace(key='secret-key', value='-'))
    assert yaml.safe_load(ant_s3.CREDENTIALS_FILE.read_text())['secret_access_key'] == 'piped-secret'
    assert ant_s3.CREDENTIALS_FILE.stat().st_mode & 0o077 == 0
    assert 'piped' not in capsys.readouterr().out


def test_set_other_keys_still_take_a_value(ant_s3):
    ant_s3.cmd_set({}, argparse.Namespace(key='bucket', value='my-bucket'))
    assert yaml.safe_load(ant_s3.CREDENTIALS_FILE.read_text())['bucket'] == 'my-bucket'


def test_the_default_region_does_not_override_the_environment_or_saved_settings(ant_s3, tmp_path, monkeypatch):
    """anthive.default.yaml's region: us-east-1 used to win over ANT_S3_REGION and `ant_s3 set region` (GitLab #75)."""
    _config(tmp_path, monkeypatch, {'bucket': 'sync-bucket'})
    monkeypatch.setenv('ANT_S3_REGION', 'fsn1')
    config = ant_s3.load_config()
    assert config['region'] == 'fsn1' and config['bucket'] == 'sync-bucket'
    monkeypatch.delenv('ANT_S3_REGION')
    ant_s3.CREDENTIALS_FILE.parent.mkdir(parents=True, exist_ok=True)
    ant_s3.CREDENTIALS_FILE.write_text(yaml.safe_dump({'region': 'nbg1'}))
    assert ant_s3.load_config()['region'] == 'nbg1'
    _config(tmp_path, monkeypatch, {'bucket': 'sync-bucket', 'region': 'eu-central-1'})
    assert ant_s3.load_config()['region'] == 'eu-central-1'          # a region the site sets still wins


def test_a_site_config_without_a_prefix_is_never_given_one_from_elsewhere(ant_s3, tmp_path, monkeypatch):
    """QA 2026-12-19: a root site (bucket set, no prefix) took ANT_S3_PREFIX or the credentials file's prefix,
    so its uploads went below another site's prefix of a shared bucket."""
    _config(tmp_path, monkeypatch, {'bucket': 'shared', 'access_key_id': 'AK'})
    monkeypatch.setenv('ANT_S3_PREFIX', 'other-site')
    assert ant_s3.load_config()['prefix'] == ''
    _config(tmp_path, monkeypatch, {'bucket': 'shared', 'prefix': 'mine'})
    assert ant_s3.load_config()['prefix'] == 'mine'
    _config(tmp_path, monkeypatch, None)            # no site config: the environment still decides
    assert ant_s3.load_config()['prefix'] == 'other-site'
