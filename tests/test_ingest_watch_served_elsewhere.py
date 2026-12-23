"""``ingest_watch.served_elsewhere``: a watcher for a site whose api runs on another host.

The start rules (api off at both levels, store commit and push on), no request to any api at all (a fake api
that fails on any call and a patched ``urlopen``), ``served`` recorded as not checked, and the incoming objects:
kept while the catalog copy is not verified or the store commit is not on its remote, deleted once both hold
(also for a DE-only deposit). The default mode keeps the 2.54.1 refusal of ``api_url: off``.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import subprocess
import urllib.request
from pathlib import Path

import pytest

import config
import ingest_watch
from ingest_pipeline import SERVED_ELSEWHERE_NOTE, Pipeline, PipelineConfig, SubprocessRunner
from tests.deposit_helpers import ADMIN, ALICE, upload
from tests.ingest_watch_helpers import FakeRunner, FakeS3
from tests.test_dataset_deposit_vark import de_body, de_files
from tests.test_dataset_deposit_watch import GROUP, make_env
from tests.test_ingest_watch import Env

REPO = Path(__file__).resolve().parent.parent
WATCH_SCRIPT = REPO / 'bin' / 'ingest' / 'ant-ingest-watch'
OK_SETTINGS = {'served_elsewhere': True, 'store_git_commit': True, 'store_git_push': True}


class FailingApi:
    """Any use of the api fails the test: in this mode the watcher must not call one."""

    base_url = 'http://must-not-be-called.invalid'

    def __getattr__(self, name):
        raise AssertionError(f'the api was used ({name}) by a served_elsewhere watcher')


class GitRunner(FakeRunner):
    """FakeRunner with a store repository that counts unpushed commits; ``push_code`` decides each push."""

    def __init__(self, report=None):
        super().__init__(report)
        self.push_code = 0
        self.unpushed = 0
        self.dirty = False

    def run(self, label, cmd, cwd=None, timeout=None):
        parts = [str(part) for part in cmd]
        if Path(parts[0]).name != 'git':
            return super().run(label, cmd, cwd, timeout)
        if 'push' in parts:
            self.commands.append(parts)
            if self.push_code == 0:
                self.unpushed = 0
            return self.push_code, 'push output'
        if 'rev-list' in parts:
            self.commands.append(parts)
            return 0, ('0' if 'HEAD..@{u}' in parts else str(self.unpushed))
        if 'diff' in parts and '--quiet' in parts:
            self.commands.append(parts)
            return (1 if self.dirty else 0), ''
        code, output = super().run(label, cmd, cwd, timeout)
        if 'commit' in parts and code == 0:
            self.unpushed += 1
        return code, output


@pytest.fixture
def no_http(monkeypatch):
    """Any urlopen fails the test."""
    calls = []

    def refuse(*args, **kwargs):
        calls.append(args)
        raise AssertionError(f'an HTTP request was made: {args}')

    monkeypatch.setattr(urllib.request, 'urlopen', refuse)
    return calls


def elsewhere(env):
    """Turn an ingest-watch test Env into a served_elsewhere watcher with a git-aware runner and no api."""
    (env.store / '.git').mkdir(exist_ok=True)
    env.runner = GitRunner()
    env.pipeline.runner = env.runner
    env.api = FailingApi()
    env.pipeline.api = env.api
    env.pipeline.config.served_elsewhere = True
    env.pipeline.config.store_git_push = True
    env.watcher.served_elsewhere = True
    env.settings.update(OK_SETTINGS)
    return env


def git_pushes(runner) -> int:
    return sum(1 for cmd in runner.commands if Path(cmd[0]).name == 'git' and 'push' in cmd)


# ── start rules ──────────────────────────────────────────────────────────────

def test_default_mode_keeps_the_2541_refusal_of_api_off():
    settings = {'served_elsewhere': False, 'store_git_commit': True, 'store_git_push': False}
    refusal = ingest_watch.api_mode_refusal(settings, config.API_OFF_URL, True)
    assert refusal and refusal.startswith('api_url is off') and 'served_elsewhere: true' in refusal
    assert ingest_watch.api_mode_refusal(settings, 'off', False)
    assert ingest_watch.api_mode_refusal(settings, 'http://127.0.0.1:8080', False) is None


@pytest.mark.parametrize('api_url,site_api_off,needle', [
    ('http://127.0.0.1:8080', True, 'http://127.0.0.1:8080'),       # ingest_watch.api_url or --api-url names one
    (config.API_OFF_URL, False, 'top-level api_url'),               # the post-step tools would call that one
    ('http://127.0.0.1:8080', False, 'must not call any api'),
])
def test_served_elsewhere_refuses_any_api(api_url, site_api_off, needle):
    refusal = ingest_watch.api_mode_refusal(OK_SETTINGS, api_url, site_api_off)
    assert refusal and needle in refusal and 'api_url: off' in refusal


def test_served_elsewhere_needs_the_store_commit_and_its_push():
    assert ingest_watch.api_mode_refusal(OK_SETTINGS, config.API_OFF_URL, True) is None
    assert ingest_watch.api_mode_refusal(OK_SETTINGS, 'off', True) is None
    no_push = ingest_watch.api_mode_refusal({**OK_SETTINGS, 'store_git_push': False}, config.API_OFF_URL, True)
    assert no_push and 'store_git_push: true' in no_push
    no_commit = ingest_watch.api_mode_refusal({**OK_SETTINGS, 'store_git_commit': False}, config.API_OFF_URL, True)
    assert no_commit and 'store_git_commit: true' in no_commit


def test_the_key_defaults_off_and_has_an_env_override(monkeypatch):
    monkeypatch.delenv('ANTHIVE_INGEST_WATCH_SERVED_ELSEWHERE', raising=False)
    assert config.get_ingest_watch_settings({})['served_elsewhere'] is False
    assert config.get_ingest_watch_settings({'ingest_watch': {'served_elsewhere': True}})['served_elsewhere'] is True
    monkeypatch.setenv('ANTHIVE_INGEST_WATCH_SERVED_ELSEWHERE', 'true')
    assert config.get_ingest_watch_settings({})['served_elsewhere'] is True
    assert 'served elsewhere' in ingest_watch.mode_line(config.get_ingest_watch_settings({}))
    monkeypatch.setenv('ANTHIVE_INGEST_WATCH_SERVED_ELSEWHERE', 'false')
    assert 'served here' in ingest_watch.mode_line(config.get_ingest_watch_settings({}))


# ── the script's build(): refusals and the wiring ────────────────────────────

def _load_watch_script():
    loader = importlib.machinery.SourceFileLoader('ant_ingest_watch_served_elsewhere', str(WATCH_SCRIPT))
    spec = importlib.util.spec_from_loader('ant_ingest_watch_served_elsewhere', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture
def script(monkeypatch, tmp_path, no_http):
    """The watcher script with a config of our own (``write(text)``), fake S3 clients and a captured log."""
    for key in list(os.environ):
        if key.startswith('ANTHIVE_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, '_WARNED_ONCE', set())
    monkeypatch.setenv('ANTHIVE_INTERNAL_SECRET', 'site-secret')
    store = tmp_path / 'store'
    store.mkdir()
    cfg_file = tmp_path / 'anthive.yaml'

    def write(text: str) -> None:
        cfg_file.write_text(f'state_dir: {tmp_path / "state"}\ntmp_dir: {tmp_path / "tmp"}\nh5adstore: {store}\n'
                            f's3:\n  bucket: test-bucket\n{text}')
        monkeypatch.setenv('ANTHIVE_CONFIG', str(cfg_file))

    module = _load_watch_script()
    fake = FakeS3()
    monkeypatch.setattr(module, 's3_clients', lambda cfg, settings, s3_cfg, store_root=None: (fake, fake, 'test-bucket'))
    lines = []
    monkeypatch.setattr(module, 'log', lambda message: lines.append(message))
    module.write = write
    module.lines = lines
    return module


def _args(**overrides):
    import argparse
    values = {'prefix': None, 'catalog_prefix': None, 'settle_seconds': None, 'post_steps': None, 'no_delete': False,
              'no_git': False, 'store': None, 'api_url': None, 'max_items': None}
    values.update(overrides)
    return argparse.Namespace(**values)


@pytest.mark.parametrize('text,args,needle', [
    ('api_url: off\n', {}, 'api_url is off'),                                                       # 2.54.1 rule
    ('ingest_watch:\n  served_elsewhere: true\n  store_git_push: true\n', {}, 'an api is named'),  # api not off
    ('api_url: off\ningest_watch:\n  served_elsewhere: true\n  store_git_push: true\n',
     {'api_url': 'http://10.0.0.5:8080'}, 'http://10.0.0.5:8080'),                                 # --api-url
    ('api_url: off\ningest_watch:\n  served_elsewhere: true\n  api_url: http://10.0.0.5:8080\n  store_git_push: true\n',
     {}, 'http://10.0.0.5:8080'),                                                                  # ingest_watch.api_url
    ('api_url: off\ningest_watch:\n  served_elsewhere: true\n', {}, 'store_git_push: true'),
    ('api_url: off\ningest_watch:\n  served_elsewhere: true\n  store_git_push: true\n', {'no_git': True},
     'store_git_commit: true'),
])
def test_the_script_refuses_to_start(script, text, args, needle):
    script.write(text)
    with pytest.raises(SystemExit) as exc:
        script.build(_args(**args))
    assert needle in str(exc.value) and str(exc.value).startswith('ERROR: ')


def test_the_script_wires_a_served_elsewhere_watcher_without_any_api(script, no_http):
    script.write('api_url: off\ningest_watch:\n  served_elsewhere: true\n  store_git_push: true\n')
    settings, _state_dir, db, watcher, _store = script.build(_args())
    try:
        assert settings['served_elsewhere'] and watcher.served_elsewhere
        assert watcher.pipeline.config.served_elsewhere
        assert watcher.artefact_publisher.api is None and watcher.h5ad_merger.api is None
        said = [line for line in script.lines if line.startswith('served elsewhere')]
        assert len(said) == 1 and 'no release' in said[0]
        assert no_http == []
    finally:
        db.close()


# ── publication: no api, served not checked, incoming deleted when pushed ────

def test_a_deposit_goes_live_without_any_api_call_and_served_is_not_checked(tmp_path, no_http):
    env = elsewhere(Env(tmp_path))
    keys = env.deposit()
    assert env.poll_twice() == {'live': 1}
    row = env.row(keys['h5ad'])
    assert row['served'] is None and row['catalog_verified'] == 1
    status = {entry['key']: entry for entry in ingest_watch.status_rows(env.db)}[keys['h5ad']]
    assert status['served'] is None and status['served_note'] == SERVED_ELSEWHERE_NOTE
    assert git_pushes(env.runner) == 1
    assert set(keys.values()) <= set(env.s3.deleted)                 # catalog verified and commit on the remote
    assert status['incoming_deleted'] and not status['incoming_kept']
    assert no_http == []


def test_an_update_swaps_without_release_or_restore(tmp_path, no_http):
    env = elsewhere(Env(tmp_path))
    env.deposit()
    assert env.poll_twice() == {'live': 1}
    env.clock_value += 10
    keys = env.deposit(seed=1, with_seeds=False)                     # new data: a minor or major update
    assert env.poll_twice() == {'live': 1}
    row = env.row(keys['h5ad'])
    assert row['kind'].startswith('update_') and row['served'] is None
    assert set(keys.values()) <= set(env.s3.deleted)
    assert no_http == []


def test_incoming_is_kept_while_the_push_fails_and_deleted_once_it_succeeds(tmp_path, no_http):
    env = elsewhere(Env(tmp_path))
    env.runner.push_code = 1
    keys = env.deposit()
    assert env.poll_twice() == {'live': 1}
    assert not set(keys.values()) & set(env.s3.deleted)
    row = env.row(keys['h5ad'])
    assert not row['deleted'] and "remote" in row['incoming_kept']
    table = ingest_watch.render_status_table(ingest_watch.status_rows(env.db))
    assert 'incoming kept' in table
    assert any('git push failed' in warning for warning in json.loads(row['warnings']))
    env.watcher.poll()                                               # still failing: kept, pushed again
    assert not set(keys.values()) & set(env.s3.deleted)
    env.runner.push_code = 0
    env.watcher.poll()                                               # the retry pushes the route's own commit
    assert set(keys.values()) <= set(env.s3.deleted)
    assert env.row(keys['h5ad'])['incoming_kept'] is None
    assert no_http == []


def test_incoming_is_kept_while_the_commit_is_not_clean_on_the_remote(tmp_path, no_http):
    env = elsewhere(Env(tmp_path))
    env.runner.dirty = True                                          # someone changed the .md after the commit
    keys = env.deposit()
    assert env.poll_twice() == {'live': 1}
    assert not set(keys.values()) & set(env.s3.deleted)
    assert 'not committed' in env.row(keys['h5ad'])['incoming_kept']


def test_incoming_is_kept_while_the_catalog_copy_is_not_verified(tmp_path, no_http):
    env = elsewhere(Env(tmp_path))
    env.s3.corrupt_upload = True                                     # same size, other bytes: ETag mismatch
    keys = env.deposit()
    assert env.poll_twice() == {'live': 1}
    row = env.row(keys['h5ad'])
    assert row['catalog_verified'] == 0 and 'catalog copy is not verified' in row['incoming_kept']
    assert git_pushes(env.runner) == 1                               # pushed, but that alone is not enough
    assert not set(keys.values()) & set(env.s3.deleted)
    env.s3.corrupt_upload = False
    env.watcher.poll()                                               # repush verifies, commit is on the remote
    assert set(keys.values()) <= set(env.s3.deleted)
    assert no_http == []


def test_delete_incoming_after_ingest_off_still_keeps_everything(tmp_path):
    env = elsewhere(Env(tmp_path, settings={'delete_incoming_after_ingest': False}))
    keys = env.deposit()
    assert env.poll_twice() == {'live': 1}
    assert not set(keys.values()) & set(env.s3.deleted)


def test_default_mode_is_unchanged(tmp_path):
    env = Env(tmp_path)
    keys = env.deposit()
    assert env.poll_twice() == {'live': 1}
    assert env.row(keys['h5ad'])['served'] == 1
    assert 'rescan' in env.api.calls
    assert set(keys.values()) <= set(env.s3.deleted)


# ── DE-only deposits ─────────────────────────────────────────────────────────

def _de_deposit(env, service):
    service.set_owner(ADMIN, 'WT6/MIC', 'alice')
    payloads = de_files()
    response = service.create(ALICE, de_body(payloads))
    upload(env.s3, response, payloads)
    service.complete(ALICE, response['deposit_id'])
    env.clock_value += 10
    return response['deposit_id']


def _de_env(tmp_path):
    env, service, _clock = make_env(tmp_path)
    (env.store / '.git').mkdir()
    env.deposit()
    assert env.poll_twice() == {'live': 1}                           # published in the default mode first
    elsewhere(env)
    env.pipeline.list_de_studies = lambda path: set()
    return env, service


def test_a_de_only_deposit_pushes_and_verifies_the_duckdb_and_waits_for_the_push(tmp_path, no_http):
    env, service = _de_env(tmp_path)
    env.runner.push_code = 1
    deposit_id = _de_deposit(env, service)
    assert env.watcher.poll().get('live') == 1
    assert [key for key in env.s3.objects if '/de/' in key]          # kept: the commit is not on the remote
    events = [event for event in service.store.events(deposit_id) if event['action'] == 'incoming_kept']
    assert events and 'remote' in events[0]['detail']
    pushed = {key for key in env.s3.objects if key.endswith(f'{GROUP}/micro.duckdb')}
    assert pushed and all('sha256' in env.s3.objects[key]['metadata'] for key in pushed)
    assert no_http == []


def test_a_de_only_deposit_is_deleted_when_verified_and_pushed(tmp_path, no_http):
    env, service = _de_env(tmp_path)
    _de_deposit(env, service)
    assert env.watcher.poll().get('live') == 1
    assert git_pushes(env.runner) == 1
    assert not [key for key in env.s3.objects if '/de/' in key]
    assert no_http == []


# ── the git check against a real repository ──────────────────────────────────

def _git(*args, cwd):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
                               'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}).stdout.strip()


def test_store_on_remote_with_a_real_repository(tmp_path):
    remote, store = tmp_path / 'remote.git', tmp_path / 'store'
    _git('init', '-q', '--bare', str(remote), cwd=tmp_path)
    _git('clone', '-q', str(remote), str(store), cwd=tmp_path)
    (store / 'README').write_text('store\n')
    _git('add', 'README', cwd=store)
    _git('commit', '-q', '-m', 'init', cwd=store)
    _git('push', '-q', '-u', 'origin', 'HEAD', cwd=store)
    pipeline = Pipeline(PipelineConfig(store_root=store, work_root=tmp_path / 'work', reports_root=tmp_path / 'r',
                                       bucket='b', store_git_push=True, served_elsewhere=True),
                        FakeS3(), SubprocessRunner(), FailingApi())
    (store / 'G').mkdir()
    md, mus = store / 'G' / 'micro.md', store / 'G' / 'micro.h5ad.mus'
    md.write_text('---\nid: MIC\n---\n')
    mus.write_text('sha256=x\n')
    on_remote, why = pipeline.store_on_remote([md, mus])
    assert not on_remote and 'not committed' in why                     # untracked
    _git('add', 'G', cwd=store)
    _git('commit', '-q', '-m', 'by a curator', cwd=store)
    on_remote, why = pipeline.store_on_remote([md, mus])
    assert not on_remote and 'remote' in why                             # committed, not pushed
    commit = _git('rev-parse', 'HEAD', cwd=store)
    assert pipeline.store_on_remote([md, mus], commit=commit)[0] is False     # someone else's commit: no push
    _git('push', '-q', cwd=store)
    other = tmp_path / 'other'                                           # a commit pushed from another clone
    _git('clone', '-q', str(remote), str(other), cwd=tmp_path)
    (other / 'NOTE').write_text('elsewhere\n')
    _git('add', 'NOTE', cwd=other)
    _git('commit', '-q', '-m', 'elsewhere', cwd=other)
    _git('push', '-q', cwd=other)
    mus.write_text('sha256=y\n')
    _git('add', 'G', cwd=store)
    subprocess.run(['git', 'commit', '-q', '-m', 'ingest'], cwd=store, check=True, capture_output=True,
                   env={**os.environ, 'GIT_AUTHOR_NAME': 'anthive ingest-watch',
                        'GIT_AUTHOR_EMAIL': 'noreply@anthive.local', 'GIT_COMMITTER_NAME': 't',
                        'GIT_COMMITTER_EMAIL': 't@t'})
    commit = _git('rev-parse', 'HEAD', cwd=store)
    assert pipeline.store_on_remote([md, mus], commit=commit) == (True, '')   # rebased onto the remote, pushed
    assert _git('rev-parse', 'HEAD', cwd=remote) == _git('rev-parse', 'HEAD', cwd=store)
    assert (store / 'NOTE').exists()
    md.write_text('---\nid: MIC\nversion: 2\n---\n')
    on_remote, why = pipeline.store_on_remote([md, mus])
    assert not on_remote and 'changes not committed' in why


def test_status_shows_the_mode(script, capsys):
    script.write('api_url: off\ningest_watch:\n  served_elsewhere: true\n  store_git_push: true\n')
    ingest_watch.StateDB(config.get_ingest_state_dir() / ingest_watch.DB_FILE).close()
    assert script.cmd_status(_args(json=False)) == 0
    assert capsys.readouterr().out.startswith('mode: served elsewhere')
    assert script.cmd_status(_args(json=True)) == 0
    assert json.loads(capsys.readouterr().out)['mode']['served_elsewhere'] is True
    script.write('')
    assert script.cmd_status(_args(json=True)) == 0
    assert json.loads(capsys.readouterr().out)['mode']['served_elsewhere'] is False


def test_a_served_elsewhere_watcher_skips_no_site_records(script):
    """Its datasets_deposit_site_id is the site it writes for (the bucket marker names it); that site's signed
    records in __deposits/<site>/ are what it imports, so they must not be skipped as a local api's own."""
    cfg = {'datasets_deposit_site_id': 'anthive'}
    assert script.remote_local_site_id(cfg, {'served_elsewhere': True}) == ''
    assert script.remote_local_site_id(cfg, {'served_elsewhere': False}) == 'anthive'
